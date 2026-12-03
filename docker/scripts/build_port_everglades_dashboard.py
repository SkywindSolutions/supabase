#!/usr/bin/env python3
"""
Build groups/grp_portEverglades/wind_tide_seastate.json — the Port Everglades
Forecasts wind + tide + sea-state customer dashboard.

Products (from the ingestion feed, verified live 2026-11-23):
  * wind_nbm  — 10 m and 30 m wind, every hour to 168 h, knots and degrees.
                ONE model serves all three sites (they are within 1.3 km).
  * tide_nbm  — water level, 7-day NBM / diffusion ensemble, ft above MLLW,
                (mean, lower, upper) = mean and 90 % interval.
  * tide_astro — water level, 30-day astronomical + sea-level-trend fallback,
                ft above MLLW, with a seasonal 90 % range.
  * gfs_wave  — sea state: significant wave height (m canonical, displayed in
                ft), primary wave period (s) and direction (deg). Per site.

DATA-SHAPE NOTE (why these panels do not use the classic run-selection CTE)
---------------------------------------------------------------------------
The Port Everglades ingestion does not publish one clean forecast run per cycle
like most groups.  Measured on the live table:

    model        startdt          rows/site   shape
    wind_nbm     hourly           286         37 single-hour rows (fhr = 0) plus
                                               2 full 168-h runs
    tide_nbm     hourly            1076       8 overlapping runs, up to 167 h
    tide_astro   NULL             720         one continuous 30-day series,
                                               startdt IS NULL
    gfs_wave     hourly            1560       11 overlapping runs, up to 190 h

A "newest run that reaches $__timeTo()" selector therefore either picks a
single-row run (wind → one point) or fails outright on tide_astro (startdt is
NULL).  Every series panel instead de-duplicates with

    SELECT DISTINCT ON (timestamp) ... ORDER BY timestamp, startdt DESC NULLS LAST

which returns the freshest forecast available for each valid hour, regardless of
which run supplied it.  This is the natural read for this feed and keeps the
chart continuous.  Note `forecastdtutc = timestamp` for every row in this group
(verified), so `timestamp` is the correct x-axis and the time filter is exact.

Datum: the intake form left the datum blank; the ingestion assumed MLLW (all
three sites use NOAA CO-OPS 8722956, South Port Everglades, with no site
adjustment).  Migration 20261123000001_port_everglades_customer_profile records
that as the storage and display vertical datum, so v_forecast_data_display
reports tide_datum = 'MLLW' with a zero offset.  THIS ASSUMPTION STILL NEEDS
CONFIRMATION FROM SKYWIND.

Units: tide ft, wave height ft (converted from canonical metres by
forecast_unit_preferences), wave period s, directions deg, wind kt.  The wind
figures are knots: the model emits m/s and the ingestion converts.

Dashboard timezone is America/New_York (all three sites share it), so charts,
tables and the Current Time tile are shown in local port time.

Usage (from supabase/docker/):
    python3 scripts/build_port_everglades_dashboard.py
"""
import copy
import json
from pathlib import Path

DASHBOARDS = (
    Path(__file__).resolve().parents[1]
    / "volumes" / "grafana" / "provisioning" / "dashboards"
)
MANSON = DASHBOARDS / "groups" / "grp_manson" / "wind_tide.json"
CUSTOMER_TIDE = DASHBOARDS / "customer" / "tide.json"
OUT = DASHBOARDS / "groups" / "grp_portEverglades" / "wind_tide_seastate.json"

GID = "grp_portEverglades"
DISPLAY_NAME = "Port Everglades Forecasts"

WIND_MODEL = "wind_nbm"
# The 7-day water-level product is the blended model (NBM + astronomical).
# The ingestion server was not publishing tide_blend until 2026-11-27, so the
# panels used tide_nbm; they moved to tide_blend once it started flowing.
# tide_blend: 6 overlapping hourly runs, 336-hour (14-day) horizon, ft/MLLW.
TIDE_MODEL = "tide_blend"
TIDE_FALLBACK_MODEL = "tide_astro"
SEA_STATE_MODEL = "gfs_wave"

# Panel-level forward windows (Grafana resolves a leading "+" to now..now+N).
WIND_WINDOW = "+7d"
TIDE_WINDOW = "+7d"
TIDE_OUTLOOK_WINDOW = "+30d"
SEA_STATE_WINDOW = "+7d"

WIND_ROW_TITLE = "Wind Forecast (Next 7 Days)"
TIDE_ROW_TITLE = "Tide Forecast (Next 7 Days)"
# Customer-facing wording (Bonnie, 2026-11-24): the section is an "extended
# outlook", not a "fallback" model, and the title reads better with a pipe
# separator.
TIDE_OUTLOOK_ROW_TITLE = "Extended Tide Outlook (30 Days)"
TIDE_OUTLOOK_PANEL_TITLE = "Extended Tide Outlook (30 Days)"
SEA_STATE_ROW_TITLE = "Sea State Forecast (Next 7 Days)"

# Lightning is shown only as a top-row tile: the count within 10 mi over the
# trailing hour.  There is no lightning chart (customer request 2026-11-24 —
# the tile is sufficient).
LIGHTNING_TILE_MINUTES = 60
# Header stays "Lightning" because the tile is w=3 of 24 and a longer header
# truncates; the window is stated in the description and in the tooltip.
LIGHTNING_TILE_TITLE = "Lightning"
# Customer-approved wording (Bonnie, 2026-11-25).  The accuracy caveat
# ("~2-3 miles, cloud-top not ground strikes") was dropped from the tooltip at
# the customer's request; it is still recorded here so the limitation is not
# lost: GLM positions are cloud-top centroids, typically within 2-3 miles.
LIGHTNING_TILE_DESCRIPTION = (
    f"Displays lightning flashes within 10 miles of the selected site over "
    f"the past {LIGHTNING_TILE_MINUTES} minutes. Updated every minute."
)

# Default selection: locid + its "Name | lat/lon" label, as the location
# variable's value/text pair.
DEFAULT_LOCATION_LOCID = "9990083"
DEFAULT_LOCATION_LABEL = (
    "Port Everglades Channel | 26\u00b0 05.5950\u2032 N, 80\u00b0 05.9286\u2032 W"
)
# The location variable's *text* is "Name | lat/lon" (see LOCATION_SQL), so
# panel titles append it with a pipe, matching the Charleston dashboard.
LOCATION_LABEL_SUFFIX = " | ${location:text}"

STAT_VALUE_SIZE = 28

# Panel ids.  Reserved: 200 = Tropical Cyclone panel (update_tc_dashboard_panel).
ID_TITLE = 150
ID_CURRENT_TIME = 100
ID_WIND_SPEED = 2
ID_WIND_GUSTS = 102
ID_WIND_DIRECTION = 101
ID_CURRENT_TIDE = 13
ID_ROW_WIND = 900
ID_ROW_TIDE = 901
ID_ROW_TIDE_OUTLOOK = 902
ID_ROW_SEA_STATE = 903
ID_WIND_FORECAST = 1
ID_TIDE_FORECAST = 10
ID_TIDE_BY_LOCATION = 11
ID_TIDE_DATA = 12
ID_TIDE_OUTLOOK = 14
ID_SEA_STATE_FORECAST = 104
ID_SEA_STATE_BY_LOCATION = 33
ID_LIGHTNING_TILE = 61
ID_WIND_BARBS = 151
ID_MAX_POT = 103
ID_PEAK_POT_TIME = 107

_GROUP_REWRITES = [("grp_manson", GID)]
_WIND_MODEL_REWRITES = [("model = 'wind_nbm'", "model = '$wind_model'")]
# Copied Manson panels filter on locname; this dashboard filters on locid (the
# location variable's value), so normalise anything inherited from a template.
_LOCATION_REWRITES = [("locname = '$location'", "locid = '$location'")]

# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

# Latest value per valid hour for the selected wind height.  See the module
# docstring for why DISTINCT ON is used instead of run selection.
WIND_FORECAST_SQL = f"""WITH src AS (
  SELECT DISTINCT ON (timestamp)
    timestamp AS "time",
    windspdmean,
    windspdlb,
    windspdub,
    (MOD(MOD(winddirmean::numeric, 360) + 360, 360))::float AS winddir_tooltip
  FROM forecast_data
  WHERE
    windspdmean IS NOT NULL
    AND locid = '$location'
    AND group_id = '{GID}'
    AND model = '$wind_model'
    AND height_m = ${{height_m:raw}}
    AND timestamp >= $__timeFrom()
    AND timestamp < $__timeTo()
  ORDER BY timestamp, startdt DESC NULLS LAST
)
SELECT
  src."time",
  src.windspdmean,
  src.windspdlb,
  src.windspdub,
  src.winddir_tooltip
FROM src
ORDER BY 1"""

WIND_SPEED_TILE_SQL = f"""SELECT
  windspdmean AS windspd
FROM forecast_data
WHERE
  windspdmean IS NOT NULL
  AND locid = '$location'
  AND group_id = '{GID}'
  AND model = '$wind_model'
  AND height_m = ${{height_m:raw}}
  AND timestamp <= NOW()::TIMESTAMPTZ
ORDER BY timestamp DESC, startdt DESC NULLS LAST
LIMIT 1"""

WIND_GUST_TILE_SQL = f"""SELECT
  windspdub AS gust
FROM forecast_data
WHERE
  windspdub IS NOT NULL
  AND locid = '$location'
  AND group_id = '{GID}'
  AND model = '$wind_model'
  AND height_m = ${{height_m:raw}}
  AND timestamp <= NOW()::TIMESTAMPTZ
ORDER BY timestamp DESC, startdt DESC NULLS LAST
LIMIT 1"""

WIND_DIRECTION_TILE_SQL = f"""SELECT
  (MOD(MOD(winddirmean::numeric, 360) + 360, 360))::float AS winddirmean
FROM forecast_data
WHERE
  winddirmean IS NOT NULL
  AND locid = '$location'
  AND group_id = '{GID}'
  AND model = '$wind_model'
  AND height_m = ${{height_m:raw}}
  AND timestamp <= NOW()::TIMESTAMPTZ
ORDER BY timestamp DESC, startdt DESC NULLS LAST
LIMIT 1"""

# Local wall-clock now, rendered by Grafana's time:MM-DD h:mm A unit in the
# dashboard timezone (America/New_York).
CURRENT_TIME_SQL = """SELECT
  EXTRACT(EPOCH FROM NOW()) * 1000 AS current_time"""

CURRENT_TIDE_TILE_SQL = f"""WITH before_pt AS (
  SELECT v.timestamp, v.tidemean_display
  FROM public.v_forecast_data_display v
  WHERE
    v.tidemean_display IS NOT NULL
    AND v.locid = '$location'
    AND v.group_id = '{GID}'
    AND v.model = '$tide_model'
    AND v.timestamp <= NOW()::TIMESTAMPTZ
  ORDER BY v.timestamp DESC, v.startdt DESC NULLS LAST
  LIMIT 1
),
after_pt AS (
  SELECT v.timestamp, v.tidemean_display
  FROM public.v_forecast_data_display v
  WHERE
    v.tidemean_display IS NOT NULL
    AND v.locid = '$location'
    AND v.group_id = '{GID}'
    AND v.model = '$tide_model'
    AND v.timestamp > NOW()::TIMESTAMPTZ
  ORDER BY v.timestamp ASC, v.startdt DESC NULLS LAST
  LIMIT 1
)
SELECT
  CASE
    WHEN b.timestamp IS NOT NULL AND a.timestamp IS NOT NULL
      THEN b.tidemean_display + (a.tidemean_display - b.tidemean_display)
        * EXTRACT(EPOCH FROM (NOW()::TIMESTAMPTZ - b.timestamp))
        / NULLIF(EXTRACT(EPOCH FROM (a.timestamp - b.timestamp)), 0)
    ELSE COALESCE(b.tidemean_display, a.tidemean_display)
  END AS tidemean_display
FROM (SELECT 1) _
LEFT JOIN before_pt b ON true
LEFT JOIN after_pt a ON true"""

# ---------------------------------------------------------------------------
# Tide series panels.
#
# PERFORMANCE (2026-11-27): these two panels started returning "No data" with a
# query timeout once the group accumulated ~100 overlapping hourly tide runs
# (an hourly run with a 168-hour horizon means ~72 rows share every valid
# hour).  The original form ran DISTINCT ON over the DISPLAY VIEW, so
# v_forecast_data_display evaluated fn_forecast_display_unit() +
# fn_convert_unit() for ALL ~12,000 candidate rows and only then deduplicated
# them down to 166.  Measured 16.5 s — over grafana_ro's statement_timeout of
# 15 s, hence "No data".
#
# Now the dedupe happens on the BASE table (cheap columns only, no function
# calls), and the display view is joined back on its PRIMARY KEY, so the unit
# and datum conversion runs 166 times instead of 12,000: 16.5 s -> ~0.3 s.
# Same shape as the Boynton/Charleston optimisation.
#
# Keep the filter list identical to the SELECT list's needs: `timestamp`,
# `startdt` and `id` are all the base table must supply.
# ---------------------------------------------------------------------------
TIDE_FORECAST_SQL = f"""WITH latest AS (
  SELECT DISTINCT ON ("timestamp")
    "timestamp" AS ts,
    id
  FROM public.forecast_data
  WHERE
    group_id = '{GID}'
    AND model = '$tide_model'
    AND locid = '$location'
    AND tidemean IS NOT NULL
    AND "timestamp" >= $__timeFrom()
    AND "timestamp" < $__timeTo()
  ORDER BY "timestamp", startdt DESC NULLS LAST
)
SELECT
  l.ts AS "time",
  v.tidemean_display,
  v.tideub_display,
  v.tidelb_display
FROM latest l
JOIN public.v_forecast_data_display v ON v.id = l.id
ORDER BY l.ts"""

TIDE_DATA_SQL = f"""WITH latest AS (
  SELECT DISTINCT ON ("timestamp")
    "timestamp" AS ts,
    id
  FROM public.forecast_data
  WHERE
    group_id = '{GID}'
    AND model = '$tide_model'
    AND locid = '$location'
    AND tidemean IS NOT NULL
    AND "timestamp" >= $__timeFrom()
    AND "timestamp" < $__timeTo()
  ORDER BY "timestamp", startdt DESC NULLS LAST
)
SELECT
  l.ts AS "Date (${{__timezone}})",
  v.tidemean_display AS "Predicted Value",
  v.tideub_display AS "Tide Upper Bound",
  v.tidelb_display AS "Tide Lower Bound"
FROM latest l
JOIN public.v_forecast_data_display v ON v.id = l.id
ORDER BY l.ts"""

# 30-day astronomical + trend fallback (startdt is NULL for this model, so no
# run-based ordering is involved).  Same base-table dedupe as the 7-day panels:
# it keeps the panels consistent and avoids paying for the view's conversion on
# rows that are about to be discarded.
TIDE_OUTLOOK_SQL = f"""WITH latest AS (
  SELECT DISTINCT ON ("timestamp")
    "timestamp" AS ts,
    id
  FROM public.forecast_data
  WHERE
    group_id = '{GID}'
    AND model = '$tide_fallback_model'
    AND locid = '$location'
    AND tidemean IS NOT NULL
    AND "timestamp" >= $__timeFrom()
    AND "timestamp" < $__timeTo()
  ORDER BY "timestamp", startdt DESC NULLS LAST
)
SELECT
  l.ts AS "time",
  v.tidemean_display,
  v.tideub_display,
  v.tidelb_display
FROM latest l
JOIN public.v_forecast_data_display v ON v.id = l.id
ORDER BY l.ts"""

# Current tide at every forecast point, interpolated between the bracketing
# samples of the freshest data available at that point (six bounded probes on a
# three-row location registry).
TIDE_BY_LOCATION_SQL = f"""SELECT
  l.locname AS "Location",
  NOW()::TIMESTAMPTZ AS "Current Time",
  CASE
    WHEN a.timestamp IS NOT NULL AND b.timestamp IS NOT NULL
      THEN b.tidemean_display + (a.tidemean_display - b.tidemean_display)
        * EXTRACT(EPOCH FROM (NOW()::TIMESTAMPTZ - b.timestamp))
        / NULLIF(EXTRACT(EPOCH FROM (a.timestamp - b.timestamp)), 0)
    ELSE COALESCE(b.tidemean_display, a.tidemean_display)
  END AS "Predicted Value",
  COALESCE(b.tide_datum, a.tide_datum) AS "Datum"
FROM public.forecast_locations l
CROSS JOIN LATERAL (
  SELECT v.timestamp, v.tidemean_display, v.tide_datum
  FROM public.v_forecast_data_display v
  WHERE
    v.group_id = '{GID}'
    AND v.model = '$tide_model'
    AND v.locname = l.locname
    AND v.tidemean_display IS NOT NULL
    AND v.timestamp <= NOW()::TIMESTAMPTZ
  ORDER BY v.timestamp DESC, v.startdt DESC NULLS LAST
  LIMIT 1
) b
LEFT JOIN LATERAL (
  SELECT v.timestamp, v.tidemean_display, v.tide_datum
  FROM public.v_forecast_data_display v
  WHERE
    v.group_id = '{GID}'
    AND v.model = '$tide_model'
    AND v.locname = l.locname
    AND v.tidemean_display IS NOT NULL
    AND v.timestamp > NOW()::TIMESTAMPTZ
  ORDER BY v.timestamp ASC, v.startdt DESC NULLS LAST
  LIMIT 1
) a ON true
WHERE l.group_id = '{GID}'
ORDER BY 1"""

SEA_STATE_FORECAST_SQL = f"""WITH src AS (
  SELECT DISTINCT ON (timestamp)
    timestamp AS "time",
    ROUND(htsgw_display::numeric, 2) AS htsgw_ft,
    ROUND(perpw_display::numeric, 1) AS perpw,
    MOD(MOD(dirpw_display::numeric, 360) + 360, 360) AS dirpw_compass,
    MOD(MOD(dirpw_display::numeric, 360) + 360, 360) AS dirpw_deg
  FROM public.v_forecast_data_display
  WHERE
    (htsgw IS NOT NULL OR perpw IS NOT NULL OR dirpw IS NOT NULL)
    AND locid = '$location'
    AND group_id = '{GID}'
    AND model = '$sea_state_model'
    AND timestamp >= $__timeFrom()
    AND timestamp < $__timeTo()
  ORDER BY timestamp, startdt DESC NULLS LAST
)
SELECT * FROM src ORDER BY 1"""

SEA_STATE_BY_LOCATION_SQL = f"""SELECT
  l.locname AS "Location",
  f.timestamp AS "Last Updated",
  ROUND(f.htsgw_display::numeric, 2) AS "Wave Height (ft)",
  ROUND(f.perpw_display::numeric, 1) AS "Wave Period (s)",
  ROUND(MOD(MOD(f.dirpw_display::numeric, 360) + 360, 360)::numeric, 0)
    AS "Wave Direction (\u00b0)"
FROM public.forecast_locations l
CROSS JOIN LATERAL (
  SELECT v.timestamp, v.htsgw_display, v.perpw_display, v.dirpw_display
  FROM public.v_forecast_data_display v
  WHERE
    v.group_id = '{GID}'
    AND v.model = '$sea_state_model'
    AND v.locname = l.locname
    AND v.htsgw IS NOT NULL
    AND v.timestamp <= NOW()::TIMESTAMPTZ
  ORDER BY v.timestamp DESC, v.startdt DESC NULLS LAST
  LIMIT 1
) f
WHERE l.group_id = '{GID}'
ORDER BY 1"""

# ---------------------------------------------------------------------------
# Wind barbs strip (Manson pattern): an ECharts scatter of direction arrows,
# one per 6-hour step, drawn directly under the wind speed chart so the
# direction is readable at a glance rather than only in the tooltip.
#
# The strip plots the direction series only; the arrow symbol is rotated to the
# direction the wind comes from, so an arrow pointing down-left means wind from
# the south-west (blowing toward the north-east).
# ---------------------------------------------------------------------------
WIND_BARBS_SQL = f"""WITH src AS (
  SELECT DISTINCT ON (timestamp)
    timestamp AS "time",
    MOD(MOD(winddirmean::numeric, 360) + 360, 360) AS dir
  FROM forecast_data
  WHERE
    winddirmean IS NOT NULL
    AND locid = '$location'
    AND group_id = '{GID}'
    AND model = '$wind_model'
    AND height_m = ${{height_m:raw}}
    AND timestamp >= $__timeFrom()
    AND timestamp < $__timeTo()
  ORDER BY timestamp, startdt DESC NULLS LAST
)
SELECT src."time", ROUND(src.dir, 1)::float AS dir
FROM src
WHERE EXTRACT(HOUR FROM src."time" AT TIME ZONE 'UTC')::int % 6 = 0
ORDER BY 1"""


# ---------------------------------------------------------------------------
# Wind barbs strip (Manson pattern): an ECharts scatter of direction arrows,
# one per 6-hour step, drawn directly under the wind speed chart so the
# direction is readable at a glance rather than only in the tooltip.
#
# The strip plots the direction series only; the arrow symbol is rotated to the
# direction the wind comes from, so an arrow pointing down-left means wind from
# the south-west (blowing toward the north-east).
# ---------------------------------------------------------------------------
WIND_BARBS_SQL = f"""WITH src AS (
  SELECT DISTINCT ON (timestamp)
    timestamp AS "time",
    MOD(MOD(winddirmean::numeric, 360) + 360, 360) AS dir
  FROM forecast_data
  WHERE
    winddirmean IS NOT NULL
    AND locid = '$location'
    AND group_id = '{GID}'
    AND model = '$wind_model'
    AND height_m = ${{height_m:raw}}
    AND timestamp >= $__timeFrom()
    AND timestamp < $__timeTo()
  ORDER BY timestamp, startdt DESC NULLS LAST
)
SELECT src."time", ROUND(src.dir, 1)::float AS dir
FROM src
WHERE EXTRACT(HOUR FROM src."time" AT TIME ZONE 'UTC')::int % 6 = 0
ORDER BY 1"""

# Top-row tile: flashes within 10 mi of the selected site in the trailing
# hour.  Single value on purpose: a second NULL-valued distance field renders
# as an empty coloured band in Grafana's stat panel.
LIGHTNING_TILE_SQL = f"""WITH site AS (
  SELECT latitude AS lat, longitude AS lon
  FROM public.forecast_locations
  WHERE group_id = '{GID}' AND locid = '$location'
  LIMIT 1
)
SELECT
  COUNT(*) AS flashes_60min
FROM public.lightning_flashes f
CROSS JOIN site
WHERE
  f.group_id = '{GID}'
  AND f.flash_time >= NOW() - INTERVAL '{LIGHTNING_TILE_MINUTES} minutes'
  AND f.flash_time <= NOW()"""

# ---------------------------------------------------------------------------
# Thunderstorm probability (POT) tiles.
#
# `pot` arrives on the wind_nbm rows (one value per valid hour, identical for
# every site and both heights — it comes from the single centre-point model),
# and equals `thunderstorm_probability` on those rows.  Range is 0–1, so the
# Grafana unit is percentunit.
#
# The window is an explicit "next 24 hours", NOT $__timeFilter: the dashboard
# looks 7 days ahead, and the tile title says 24 h.  (The Manson tile of the
# same name uses $__timeFilter, so it actually spans whatever window the time
# picker shows — that label is optimistic there.)
#
# `DISTINCT ON (timestamp)` because each valid hour exists once per height.
# ---------------------------------------------------------------------------
POT_MAX_TILE_SQL = f"""SELECT
  MAX(pot) AS pot
FROM (
  SELECT DISTINCT ON (timestamp) timestamp, pot
  FROM forecast_data
  WHERE
    pot IS NOT NULL
    AND locid = '$location'
    AND group_id = '{GID}'
    AND model = '$wind_model'
    AND timestamp >= NOW()::TIMESTAMPTZ
    AND timestamp <= NOW()::TIMESTAMPTZ + INTERVAL '24 hours'
  ORDER BY timestamp, startdt DESC NULLS LAST
) s"""

POT_PEAK_TILE_SQL = f"""SELECT
  EXTRACT(EPOCH FROM timestamp) * 1000 AS peak_time
FROM (
  SELECT DISTINCT ON (timestamp) timestamp, pot
  FROM forecast_data
  WHERE
    pot IS NOT NULL
    AND locid = '$location'
    AND group_id = '{GID}'
    AND model = '$wind_model'
    AND timestamp >= NOW()::TIMESTAMPTZ
    AND timestamp <= NOW()::TIMESTAMPTZ + INTERVAL '24 hours'
  ORDER BY timestamp, startdt DESC NULLS LAST
) s
ORDER BY pot DESC, timestamp ASC
LIMIT 1"""

# ---------------------------------------------------------------------------
# Template variables.  Model variables are `custom` (no query) because the
# model names are fixed by the ingestion contract; a fact-table DISTINCT would
# cost a round-trip on every load for a value that never changes.
# ---------------------------------------------------------------------------
# The location dropdown shows "Name | 26° 05.5950′ N, 80° 05.9286′ W" and
# carries locid as its VALUE, so every panel filters on locid.  That is what
# lets the label carry coordinates without touching the ingested locname
# strings (the Port Everglades feed publishes bare site names).
# Format matches the Charleston dashboard: degrees plus decimal minutes to
# four places, hemisphere suffix.
LOCATION_SQL = f"""SELECT
  l.locid AS __value,
  l.locname
    || ' | '
    || to_char(trunc(abs(l.latitude)), 'FM00') || '\u00b0 '
    || to_char((abs(l.latitude) - trunc(abs(l.latitude))) * 60, 'FM00.0000')
    || '\u2032 ' || CASE WHEN l.latitude >= 0 THEN 'N' ELSE 'S' END
    || ', '
    || to_char(trunc(abs(l.longitude)), 'FM00') || '\u00b0 '
    || to_char((abs(l.longitude) - trunc(abs(l.longitude))) * 60, 'FM00.0000')
    || '\u2032 ' || CASE WHEN l.longitude >= 0 THEN 'E' ELSE 'W' END
    AS __text
FROM public.forecast_locations l
WHERE l.group_id = '{GID}'
  AND l.latitude IS NOT NULL
  AND l.longitude IS NOT NULL
ORDER BY l.locname"""
DATUM_SQL = f"""SELECT COALESCE(
  (SELECT public.fn_vertical_datum_name('{GID}', l.locid)
   FROM public.forecast_locations l
   WHERE l.group_id = '{GID}' AND l.locid = '$location'
   LIMIT 1),
  (SELECT f.datum
   FROM public.forecast_data f
   WHERE f.group_id = '{GID}'
     AND f.locid = '$location'
     AND f.tidemean IS NOT NULL
     AND f.datum IS NOT NULL
   ORDER BY f.timestamp DESC
   LIMIT 1)
)"""

# Header: group title plus the live "Name | lat/lon" label, the same format
# and style as the Charleston dashboard.  The coordinates come from the
# location variable, so they follow the dropdown and need no extra panel.
TITLE_HTML = (
    '<div style="padding:2px 6px;">'
    '<div style="font-size:30px;font-weight:700;line-height:1.25;'
    'color:#3274D9;">Port Everglades, Florida</div>'
    '<div style="font-size:15px;margin-top:4px;color:rgba(128,128,128,0.95);">'
    "${location:text}"
    "</div></div>"
)


def _load(path: Path) -> dict:
    with open(path) as fh:
        return json.load(fh)


def panel_by_id(dashboard: dict, panel_id: int) -> dict:
    for panel in dashboard.get("panels", []):
        if panel.get("id") == panel_id:
            return copy.deepcopy(panel)
    raise KeyError(f"panel id {panel_id} not found in source dashboard")


def rewrite_strings(obj, replacements: list[tuple[str, str]]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, str):
                for old, new in replacements:
                    if old in value:
                        value = value.replace(old, new)
                obj[key] = value
            else:
                rewrite_strings(value, replacements)
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            if isinstance(value, str):
                for old, new in replacements:
                    if old in value:
                        value = value.replace(old, new)
                obj[index] = value
            else:
                rewrite_strings(value, replacements)


def build_title_panel() -> dict:
    return {
        "datasource": {"type": "postgres", "uid": "supabase-postgres"},
        "fieldConfig": {"defaults": {}, "overrides": []},
        "gridPos": {"h": 4, "w": 24, "x": 0, "y": 0},
        "id": ID_TITLE,
        "options": {
            "code": {
                "language": "html",
                "showLineNumbers": False,
                "showMiniMap": False,
            },
            "content": TITLE_HTML,
            "mode": "html",
        },
        "title": "",
        "type": "text",
    }


def build_row_panel(panel_id: int, title: str, y: int) -> dict:
    return {
        "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
        "id": panel_id,
        "panels": [],
        "title": title,
        "type": "row",
    }


def pin_time_window(panel: dict, span: str) -> None:
    panel["timeFrom"] = span
    panel["timeShift"] = None
    panel["hideTimeOverride"] = False


def set_stat_text_size(panel: dict, value_size: int = STAT_VALUE_SIZE) -> None:
    options = panel.setdefault("options", {})
    options["textMode"] = "value"
    options["text"] = {"valueSize": value_size}


def build_lightning_tile() -> dict:
    """Top-row tile: flashes within 10 mi of the selected site in the last hour.

    Lightning is the only *observed* product on the dashboard, so its status
    sits with the other at-a-glance tiles.  Thresholds are traffic-light
    (0 green, 1-4 yellow, 5+ red) and the tile is double-width (w=6 of 24) so a
    storm count is still visually prominent.

    The description is the customer-approved wording (Bonnie, 2026-11-24) and
    is deliberately non-technical: it says what the number means and how far
    off a position can be without naming the satellite or the ingest.
    """
    count_steps = [
        {"color": "green", "value": None},
        {"color": "yellow", "value": 1},
        {"color": "red", "value": 5},
    ]
    return {
        "datasource": {"type": "postgres", "uid": "supabase-postgres"},
        "description": LIGHTNING_TILE_DESCRIPTION,
        "fieldConfig": {
            "defaults": {
                "color": {"mode": "thresholds"},
                "mappings": [],
                "thresholds": {"mode": "absolute", "steps": count_steps},
                "unit": "short",
                "decimals": 0,
            },
            "overrides": [
                {
                    "matcher": {"id": "byName", "options": "flashes_60min"},
                    "properties": [
                        {"id": "displayName", "value": "Flashes"},
                        {"id": "decimals", "value": 0},
                        {"id": "thresholds",
                         "value": {"mode": "absolute",
                                   "steps": count_steps}},
                    ],
                },
            ],
        },
        "gridPos": {"h": 3, "w": 6, "x": 3, "y": 4},
        "id": ID_LIGHTNING_TILE,
        "options": {
            "colorMode": "background",
            "graphMode": "none",
            "justifyMode": "center",
            "orientation": "auto",
            "reduceOptions": {
                "calcs": ["lastNotNull"],
                "fields": "",
                "values": False,
            },
            "textMode": "value",
            "text": {"valueSize": 34},
        },
        "targets": [
            {
                "datasource": {"type": "postgres", "uid": "supabase-postgres"},
                "editorMode": "code",
                "format": "table",
                "rawQuery": True,
                "rawSql": LIGHTNING_TILE_SQL,
                "refId": "A",
            }
        ],
        "title": LIGHTNING_TILE_TITLE,
        "type": "stat",
    }


def build_wind_barbs_panel() -> dict:
    """Strip of direction arrows under the wind chart (the Manson pattern).

    A scatter of one arrow per 6-hour step, rotated to the direction the wind
    comes from, so the wind direction is readable at a glance instead of only
    in the tooltip of the chart above.

    Timezone: the ECharts option below formats its own axis labels, and this
    dashboard runs in America/New_York.  ECharts can only render UTC or
    browser-local time, so the labels are formatted with ``Intl`` against the
    dashboard timezone while the tick *positions* use the true epoch values —
    that keeps the arrows exactly aligned with the uPlot chart above.
    """
    get_option = """const TZ = 'America/New_York';
const theme = context.grafana.theme;
const labelColor = theme.colors.text.secondary;
const lineColor = theme.colors.border.weak;
const arrowColor = theme.visualization && theme.visualization.getColorByName
  ? theme.visualization.getColorByName('blue')
  : '#5794F2';
const data = context.panel.data;
const tr = data.timeRange;
let times = [], dirs = [];
(context.panel.data.series || []).forEach((s) => {
  const f = s.fields || [];
  const tf = f.find((x) => x.type === 'time');
  const df = f.find((x) => x.name === 'dir');
  if (tf && df && !times.length) { times = tf.values; dirs = df.values; }
});
const COMPASS = ['N','NNE','NE','ENE','E','ESE','SE','SSE','S','SSW','SW','WSW','W','WNW','NW','NNW'];
const compass = (d) => COMPASS[Math.round((((d % 360) + 360) % 360) / 22.5) % 16];
// Format in the dashboard timezone without relying on the browser's locale.
// (Do NOT use context.echarts.format.formatTime: its token engine leaves an
// unrecognised hour token literal, which rendered labels as "10/14 HH:00".)
const parts = (ms) => {
  const o = {};
  new Intl.DateTimeFormat('en-US', {
    timeZone: TZ, month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  }).formatToParts(new Date(ms)).forEach((p) => { o[p.type] = p.value; });
  return o;
};
const fmtTime = (ms) => {
  const p = parts(ms);
  const hh = p.hour === '24' ? '00' : p.hour;
  return p.month + '/' + p.day + ' ' + hh + ':' + p.minute;
};
const pts = [];
for (let i = 0; i < times.length; i++) {
  const d = Number(dirs[i]);
  if (!isFinite(d)) continue;
  pts.push({ value: [times[i], 0.5], symbolRotate: d, deg: Math.round(((d % 360) + 360) % 360) });
}
return {
  animation: false,
  useUTC: false,
  backgroundColor: 'transparent',
  grid: { left: 78, right: 15, top: 2, bottom: 24, containLabel: false },
  tooltip: {
    trigger: 'item',
    formatter: (p) => fmtTime(p.value[0]) + '   ' + compass(p.data.symbolRotate) + ' (' + p.data.deg + '\\u00b0)'
  },
  xAxis: {
    type: 'time',
    min: tr.from.valueOf(),
    max: tr.to.valueOf(),
    axisLine: { show: true, lineStyle: { color: lineColor } },
    axisTick: { show: false },
    axisLabel: {
      show: true,
      hideOverlap: true,
      fontSize: 11,
      margin: 8,
      color: labelColor,
      formatter: (v) => fmtTime(v)
    },
    splitLine: { show: true, lineStyle: { color: lineColor } },
    splitNumber: 7
  },
  yAxis: { type: 'value', min: 0, max: 1, show: false },
  series: [{
    type: 'scatter',
    symbol: 'path://M0,-10 L6.5,8 L0,4 L-6.5,8 Z',
    symbolSize: 20,
    itemStyle: { color: arrowColor },
    data: pts
  }]
};"""
    return {
        "datasource": {"type": "postgres", "uid": "supabase-postgres"},
        "description": (
            "Wind direction at the selected height, one arrow per 6 hours. "
            "Each arrow points in the direction the wind is blowing toward; "
            "the tooltip gives the compass point and degrees the wind comes "
            "from. Hover an arrow for its exact time and bearing."
        ),
        "fieldConfig": {"defaults": {}, "overrides": []},
        "gridPos": {"h": 3, "w": 24, "x": 0, "y": 19},
        "id": ID_WIND_BARBS,
        "options": {
            "editorMode": "code",
            "getOption": get_option,
            "renderer": "canvas",
        },
        "targets": [
            {
                "datasource": {"type": "postgres", "uid": "supabase-postgres"},
                "editorMode": "code",
                "format": "time_series",
                "rawQuery": True,
                "rawSql": WIND_BARBS_SQL,
                "refId": "A",
            }
        ],
        "title": "",
        "type": "volkovlabs-echarts-panel",
    }


def build_templating() -> dict:
    pg = {"type": "postgres", "uid": "supabase-postgres"}

    def query_var(name, label, sql, current=None, hide=2, refresh=2,
                  current_text=None, current_value=None):
        var = {
            "datasource": pg,
            "definition": sql,
            "hide": hide,
            "includeAll": False,
            "multi": False,
            "name": name,
            "options": [],
            "query": sql,
            "refresh": refresh,
            "regex": "",
            "sort": 0,
            "type": "query",
            "label": label,
        }
        if current_text is not None:
            var["current"] = {"text": current_text, "value": current_value}
        elif current is not None:
            var["current"] = {"text": current, "value": current}
        return var

    def custom_var(name, label, value, text=None, options=None, hide=2):
        text = value if text is None else text
        if options is None:
            options = [{"text": text, "value": value, "selected": True}]
        return {
            "current": {"text": text, "value": value},
            "hide": hide,
            "includeAll": False,
            "multi": False,
            "name": name,
            "options": options,
            "query": value,
            "type": "custom",
            "label": label,
        }

    return {
        "list": [
            custom_var("wind_model", "Wind Model", WIND_MODEL),
            custom_var("tide_model", "Tide Model", TIDE_MODEL),
            custom_var(
                "tide_fallback_model", "Tide Fallback Model", TIDE_FALLBACK_MODEL
            ),
            custom_var("sea_state_model", "Sea State Model", SEA_STATE_MODEL),
            # Visible dropdown.  The VALUE is locid (what every panel filters
            # on); the TEXT is "Name | lat/lon", which the header and the panel
            # titles display via ${location:text}.
            query_var(
                "location",
                "Location",
                LOCATION_SQL,
                current_text=DEFAULT_LOCATION_LABEL,
                current_value=DEFAULT_LOCATION_LOCID,
                hide=0,
            ),
            # Visible height selector.  Text equals value ("10" / "30") so
            # panel titles can interpolate `${height_m} m` unambiguously; the
            # same value is what the SQL compares against height_m.
            {
                "current": {"text": "10", "value": "10"},
                "hide": 0,
                "includeAll": False,
                "multi": False,
                "name": "height_m",
                "options": [
                    {"text": "10", "value": "10", "selected": True},
                    {"text": "30", "value": "30", "selected": False},
                ],
                "query": "10, 30",
                "type": "custom",
                "label": "Wind Height (m)",
            },
            query_var("datum", "Datum", DATUM_SQL, "MLLW", refresh=1),
        ]
    }


def main() -> None:
    manson = _load(MANSON)
    customer_tide = _load(CUSTOMER_TIDE)

    title_panel = build_title_panel()

    # Wind
    current_time = panel_by_id(manson, ID_CURRENT_TIME)
    wind_speed = panel_by_id(manson, ID_WIND_SPEED)
    wind_direction = panel_by_id(manson, ID_WIND_DIRECTION)
    wind_forecast = panel_by_id(manson, ID_WIND_FORECAST)

    # Tide
    current_tide = panel_by_id(manson, ID_CURRENT_TIDE)
    tide_forecast = panel_by_id(manson, ID_TIDE_FORECAST)
    tide_data = panel_by_id(manson, ID_TIDE_DATA)
    tide_outlook = panel_by_id(manson, ID_TIDE_FORECAST)
    tide_by_location = panel_by_id(customer_tide, 4)

    # Sea state (the chart and its by-location table carry the wave data;
    # customer request 2026-11-24: no wave tiles in the top row)
    sea_state = panel_by_id(manson, ID_SEA_STATE_FORECAST)
    sea_state_by_location = panel_by_id(customer_tide, 4)

    # Lightning (top-row tile only) and the wind barbs strip
    lightning_tile = build_lightning_tile()
    wind_barbs = build_wind_barbs_panel()

    # Gusts tile, copied from Manson (id 102) so the styling matches.  Manson
    # reads windspdub, i.e. the 90% upper bound of the wind-speed range, and
    # this dashboard does the same; the tile description says so.
    gusts = panel_by_id(manson, ID_WIND_GUSTS)

    # Thunderstorm probability tiles, copied from Manson so the styling and
    # thresholds match.  The wind_nbm rows now carry `pot` (0-1 fraction).
    max_pot = panel_by_id(manson, ID_MAX_POT)
    peak_pot_time = panel_by_id(manson, ID_PEAK_POT_TIME)

    # ------------------------------------------------------- string rewrites
    for panel in (
        title_panel,
        current_time,
        wind_speed,
        gusts,
        wind_direction,
        wind_forecast,
        wind_barbs,
        current_tide,
        tide_forecast,
        tide_data,
        tide_outlook,
        tide_by_location,
        sea_state,
        sea_state_by_location,
        max_pot,
        peak_pot_time,
    ):
        rewrite_strings(panel, _GROUP_REWRITES)
        rewrite_strings(panel, _LOCATION_REWRITES)
    for panel in (wind_speed, gusts, wind_direction, wind_forecast, wind_barbs,
                  max_pot, peak_pot_time):
        rewrite_strings(panel, _WIND_MODEL_REWRITES)

    # ------------------------------------------------------------- ids/titles
    for panel, panel_id in (
        (current_time, ID_CURRENT_TIME),
        (wind_speed, ID_WIND_SPEED),
        (gusts, ID_WIND_GUSTS),
        (wind_direction, ID_WIND_DIRECTION),
        (wind_forecast, ID_WIND_FORECAST),
        (current_tide, ID_CURRENT_TIDE),
        (tide_forecast, ID_TIDE_FORECAST),
        (tide_data, ID_TIDE_DATA),
        (tide_outlook, ID_TIDE_OUTLOOK),
        (tide_by_location, ID_TIDE_BY_LOCATION),
        (sea_state, ID_SEA_STATE_FORECAST),
        (sea_state_by_location, ID_SEA_STATE_BY_LOCATION),
        (wind_barbs, ID_WIND_BARBS),
        (max_pot, ID_MAX_POT),
        (peak_pot_time, ID_PEAK_POT_TIME),
    ):
        panel["id"] = panel_id

    # ------------------------------------------------------------- new SQL
    current_time["targets"][0]["rawSql"] = CURRENT_TIME_SQL
    current_time["description"] = "Current local time at the forecast location."

    wind_speed["targets"][0]["rawSql"] = WIND_SPEED_TILE_SQL
    wind_speed["description"] = (
        "Most recent predicted wind speed at the selected height."
    )
    wind_direction["targets"][0]["rawSql"] = WIND_DIRECTION_TILE_SQL
    wind_direction["description"] = (
        "Most recent predicted wind direction (the direction the wind comes "
        "from) at the selected height."
    )
    gusts["targets"][0]["rawSql"] = WIND_GUST_TILE_SQL
    gusts["description"] = (
        "The strongest wind the forecast considers likely at the selected height."
    )

    max_pot["targets"][0]["rawSql"] = POT_MAX_TILE_SQL
    max_pot["description"] = (
        "Highest chance of a thunderstorm in the next 24 hours at the selected "
        "location. Thresholds: green below 25%, yellow from 25%, orange from "
        "50%, red from 75%."
    )
    peak_pot_time["targets"][0]["rawSql"] = POT_PEAK_TILE_SQL
    peak_pot_time["description"] = (
        "Time of the highest thunderstorm probability within the next 24 "
        "hours at the selected location (the value shown in the tile beside "
        "this one)."
    )
    wind_forecast["targets"][0]["rawSql"] = WIND_FORECAST_SQL
    wind_forecast["description"] = (
        "Predicted wind speed (kt) with the 90 % lower/upper bounds at the "
        "selected height."
    )

    current_tide["targets"][0]["rawSql"] = CURRENT_TIDE_TILE_SQL
    tide_forecast["targets"][0]["rawSql"] = TIDE_FORECAST_SQL
    tide_data["targets"][0]["rawSql"] = TIDE_DATA_SQL
    tide_outlook["targets"][0]["rawSql"] = TIDE_OUTLOOK_SQL
    tide_outlook["title"] = TIDE_OUTLOOK_PANEL_TITLE
    # Customer-facing wording (Bonnie, 2026-11-24): "fallback model" and
    # "GFS / GFS-Wave inputs" are internal jargon; this says what the chart is
    # for instead.
    tide_outlook["description"] = (
        "Provides a 30-day tide outlook with a seasonal 90% prediction range "
        "to support advance planning and operational decisions."
    )
    tide_by_location["targets"][0]["rawSql"] = TIDE_BY_LOCATION_SQL
    tide_by_location["description"] = (
        "Current tide height at each Port Everglades forecast point, "
        "interpolated between the bracketing samples of the freshest run. "
        "Heights are relative to the datum shown in the Datum column."
    )

    sea_state["targets"][0]["rawSql"] = SEA_STATE_FORECAST_SQL
    sea_state["title"] = "Sea State Forecast"
    sea_state["description"] = (
        "Wave sea-state forecast: significant wave height (ft, left axis), "
        "primary wave period (s, right axis), and primary wave direction "
        "(compass + degrees in the tooltip) at each forecast hour. Wave height "
        "is deterministic; low/central/high differ only by the stated "
        "assumptions."
    )
    sea_state_by_location["targets"][0]["rawSql"] = SEA_STATE_BY_LOCATION_SQL
    sea_state_by_location["title"] = "Sea State by Location"
    sea_state_by_location["description"] = (
        "Most recent significant wave height, primary wave period and primary "
        "wave direction at each Port Everglades forecast point."
    )
    sea_state_by_location["fieldConfig"]["overrides"] = [
        {
            "matcher": {"id": "byName", "options": "Last Updated"},
            "properties": [{"id": "unit", "value": "dateTimeAsLocal"}],
        },
        {
            "matcher": {"id": "byName", "options": "Wave Height (ft)"},
            "properties": [
                {"id": "unit", "value": "lengthft"},
                {"id": "decimals", "value": 2},
                {
                    "id": "custom.cellOptions",
                    "value": {"type": "color-background", "mode": "gradient"},
                },
                {
                    "id": "thresholds",
                    "value": {
                        "mode": "absolute",
                        "steps": [
                            {"color": "green", "value": None},
                            {"color": "yellow", "value": 3},
                            {"color": "red", "value": 6},
                        ],
                    },
                },
            ],
        },
        {
            "matcher": {"id": "byName", "options": "Wave Period (s)"},
            "properties": [
                {"id": "unit", "value": "s"},
                {"id": "decimals", "value": 1},
            ],
        },
        {
            "matcher": {"id": "byName", "options": "Wave Direction (\u00b0)"},
            "properties": [{"id": "unit", "value": "degree"}],
        },
    ]

    # --------------------------------------------- location in panel titles
    for panel in (wind_forecast, tide_forecast, tide_outlook,
                  tide_data, sea_state):
        panel["title"] = f"{panel['title']}{LOCATION_LABEL_SUFFIX}"
    # Top row: Manson's tile set and styling, plus the lightning tile.
    # Labels stay short so eight/nine narrow boxes each fit one line.
    wind_speed["title"] = "Wind Speed"
    gusts["title"] = "Gusts"
    wind_direction["title"] = "Direction"
    current_tide["title"] = "Current Tide"
    # Eight tiles share one 24-column row (Manson has seven), so all eight get
    # w=3 — equal boxes like Manson's wind tiles — and every header is kept to
    # ~13 characters, which is what a w=3 header fits once Grafana reserves
    # space for the info icon.  Descriptions carry the full wording.
    current_time["title"] = "Time"
    lightning_tile["title"] = "Lightning"
    max_pot["title"] = "Storm % 24h"
    peak_pot_time["title"] = "Peak Time"

    # --------------------------------------------------------- panel windows
    pin_time_window(wind_forecast, WIND_WINDOW)
    pin_time_window(tide_forecast, TIDE_WINDOW)
    pin_time_window(tide_data, TIDE_WINDOW)
    pin_time_window(tide_outlook, TIDE_OUTLOOK_WINDOW)
    pin_time_window(sea_state, SEA_STATE_WINDOW)

    # The barbs strip must show exactly the same window as the chart above it.
    pin_time_window(wind_barbs, WIND_WINDOW)

    for tile in (current_time, lightning_tile, wind_speed, gusts,
                 wind_direction, current_tide, max_pot, peak_pot_time):
        set_stat_text_size(tile)
    # Lightning keeps the larger value size for prominence.
    lightning_tile["options"]["text"] = {"valueSize": 34}
    # The peak-time value ("11-25 7:00 AM") needs the smaller Manson size to
    # stay on one line in a w=3 tile.
    peak_pot_time["options"]["text"] = {"valueSize": 20}
    # A full date + time wraps in a narrow tile; the chart axes carry the date.
    current_time["fieldConfig"]["defaults"]["unit"] = "time:HH:mm"

    # ------------------------------------------------------------- grid layout
    # Customer order (Bonnie, 2026-11-24): wind first with the barbs strip
    # directly beneath it, then sea state, then the 7-day tide, then the
    # 30-day outlook.  Lightning is a top-row tile only.
    #
    # y=0   header title (h=4)
    # y=4   tile row (h=3): Time | Lightning | Wind Speed | Gusts |
    #       Direction | Current Tide
    # y=7   "Wind Forecast (Next 7 Days)" row
    # y=8   wind chart (h=11)
    # y=19  wind barbs strip (h=3)
    # y=22  "Sea State Forecast (Next 7 Days)" row
    # y=23  sea state chart (h=11)
    # y=34  Sea State by Location table (h=7)
    # y=41  "Tide Forecast (Next 7 Days)" row
    # y=42  tide chart (h=10)
    # y=52  Tide by Location (w=10) | Tide Forecast Data (w=14), h=9
    # y=61  "Extended Tide Outlook (30 Days)" row
    # y=62  tide outlook chart (h=10)
    # Top-row tiles, left to right (Manson order with the lightning tile after
    # the time box).  Eight equal w=3 boxes sum to 24.
    TOP_ROW_TILES = (
        (current_time, 0, 3),
        (lightning_tile, 3, 3),
        (wind_speed, 6, 3),
        (gusts, 9, 3),
        (wind_direction, 12, 3),
        (current_tide, 15, 3),
        (max_pot, 18, 3),
        (peak_pot_time, 21, 3),
    )

    title_panel["gridPos"] = {"h": 4, "w": 24, "x": 0, "y": 0}
    for panel, x, w in TOP_ROW_TILES:
        panel["gridPos"] = {"h": 3, "w": w, "x": x, "y": 4}
    wind_forecast["gridPos"] = {"h": 11, "w": 24, "x": 0, "y": 8}
    wind_barbs["gridPos"] = {"h": 3, "w": 24, "x": 0, "y": 19}
    sea_state["gridPos"] = {"h": 11, "w": 24, "x": 0, "y": 23}
    sea_state_by_location["gridPos"] = {"h": 7, "w": 24, "x": 0, "y": 34}
    tide_forecast["gridPos"] = {"h": 10, "w": 24, "x": 0, "y": 42}
    tide_by_location["gridPos"] = {"h": 9, "w": 10, "x": 0, "y": 52}
    tide_data["gridPos"] = {"h": 9, "w": 14, "x": 10, "y": 52}
    tide_outlook["gridPos"] = {"h": 10, "w": 24, "x": 0, "y": 62}

    panels = [
        title_panel,
        *[p for p, _, _ in TOP_ROW_TILES],
        build_row_panel(ID_ROW_WIND, WIND_ROW_TITLE, y=7),
        wind_forecast,
        wind_barbs,
        build_row_panel(ID_ROW_SEA_STATE, SEA_STATE_ROW_TITLE, y=22),
        sea_state,
        sea_state_by_location,
        build_row_panel(ID_ROW_TIDE, TIDE_ROW_TITLE, y=41),
        tide_forecast,
        tide_by_location,
        tide_data,
        build_row_panel(ID_ROW_TIDE_OUTLOOK, TIDE_OUTLOOK_ROW_TITLE, y=61),
        tide_outlook,
    ]

    dashboard = {
        "annotations": copy.deepcopy(manson["annotations"]),
        "description": (
            "Wind (10 m and 30 m), sea-state, tide and extended tide outlook "
            "for Port Everglades Forecasts at Mangroves, Channel and Turning "
            "Basin East. Tide heights are ft above MLLW (assumed datum \u2014 "
            "pending confirmation); wave height is shown in feet. The "
            "lightning tile counts observed flashes within 10 mi over the "
            "last hour; everything else is forecast."
        ),
        "editable": False,
        "fiscalYearStartMonth": 0,
        "graphTooltip": 1,
        "id": None,
        "links": [],
        "panels": panels,
        # 1 minute so the lightning panel follows its minute-by-minute ingest.
        # Grafana has no per-panel refresh: every panel re-queries at this
        # interval, and every query on this dashboard is sub-second.
        "refresh": "1m",
        "schemaVersion": 39,
        "tags": ["customer", "port everglades", "wind", "tide", "sea state",
                 "lightning", "combined"],
        "templating": build_templating(),
        "time": {"from": "now", "to": "now+7d"},
        "timepicker": {},
        "timezone": "America/New_York",
        "title": f"{DISPLAY_NAME} \u2014 Wind, Tide & Sea State Forecast",
        # Grafana 12 silently loses mixed-case dashboard/folder UIDs: a lookup
        # of "...-grp_portEverGlades" returns 404 for every user (including
        # admin) while the identical lowercase UID resolves 100% of the time.
        # The group_id must keep its capital E (it is the ingestion key), so the
        # UID alone is lowercased.  Same for the folderUid in dashboards.yaml
        # (cust-grp-porteverglades).
        "uid": f"wind_tide_seastate-{GID.lower()}",
        "version": 1,
        "weekStart": "",
    }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, "w") as fh:
        json.dump(dashboard, fh, indent=2)
        fh.write("\n")

    print(f"Wrote {OUT}")
    print(f"  panels: {len(dashboard['panels'])}")
    for panel in dashboard["panels"]:
        grid = panel.get("gridPos", {})
        print(
            f"    id={panel.get('id'):<4} y={grid.get('y'):<3} x={grid.get('x'):<3} "
            f"w={grid.get('w'):<3} h={grid.get('h'):<3} {panel.get('type'):<24} "
            f"title={panel.get('title')!r}"
        )


if __name__ == "__main__":
    main()
