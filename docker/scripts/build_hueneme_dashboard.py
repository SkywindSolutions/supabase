#!/usr/bin/env python3
"""
Build groups/grp_hueneme/wind_visibility.json — the Port Hueneme Forecasts
wind + visibility dashboard.

Reuse strategy (per the task: combine two proven customer dashboards):
  * VISIBILITY portion <- groups/grp_mobilebay/wind_visibility.json
    Mobile Bay is the reference visibility dashboard:
      - "Visibility Forecast" (vismean with vislb/visub bounds + shaded band)
      - "Current Visibility" stat tile
      - "Probability of Reduced Visibility" (probvis15)
      - "Visibility by Location" table
  * WIND portion <- groups/grp_gator/wind_tide.json
    Gator is the reference wind dashboard:
      - "Wind Forecast": wind speed (mean + lb/ub band) on the left y-axis with
        the predicted direction drawn on the right y-axis.  The direction
        series use fn_wrap_directions() so the 359 deg -> 0 deg wrap does not
        draw a spurious full-height line, and 8-point OCTANT range mappings
        keyed to the actual 50-degree axis ticks so the tooltip reads
        N/NE/E/SE/S/SW/W/NW.
      - "Current Time", "Wind Speed", "Direction", "Gusts" stat tiles.
    The Gator thunderstorm tiles ("Max Prob of Thunderstorms (24h)",
    "Peak Prob Time") are NOT carried over — grp_hueneme has no
    thunderstorm_probability data.

Verified against the DB on 2026-10-29 (docker exec supabase-db psql):
  * grp_hueneme / "Port Hueneme Forecasts", default_timezone America/Los_Angeles,
    customer_groups.metadata = {} (no display-name overrides, no feature flags).
  * 4 locations, all America/Los_Angeles with coordinates, region
    "Port Hueneme, CA":
      Channel Islands Lighthouse    (locid 9990076)
      Channel Islands Dock 2 West   (locid 9990077)
      Channel Islands Dock 1 East   (locid 9990078)
      Channel Islands Sea Buoy      (locid 9990079)
  * fog_1 — VISIBILITY ONLY.  vismean / vislb / visub / vismedian / probvis15
    populated for all 26,568 rows (vismean 4.05-5.40 nmi, vislb 0.42-5.40,
    visub -> 5.40 ceiling, probvis15 0.000-0.097).  36 hourly points per run,
    hourly runs.  probvis1/075/05, obsvis and hrrrvis are NULL, and the panels
    never reference them.
  * wind_nbm — WIND ONLY, at TWO heights (10 m and 30 m):
    windspdmean / windspdlb / windspdub / winddirmean / winddirlb / winddirub
    populated at both heights, 168 h horizon (7 days), ~hourly runs.
    `windspd` and `gust` are NULL, so the height variable must key off
    windspdmean (the Mobile Bay/Gator templates key off windspd — that would
    return an empty height list here).
  * model_1 — carries nbmvis only (no vismean/vislb/visub/probvis15).  Not used:
    it cannot feed the Mobile Bay visibility panels.
  * No tide data at all (tidemean/astrotide NULL everywhere) => no tide section.

DESIGN NOTES / DEVIATIONS
  * TWO hidden model variables: `wind_model` (default wind_nbm) and
    `visibility_model` (default fog_1).  A single `$model` cannot work because
    the wind and visibility panels query different models (the same split that
    scripts/default_models.json flags as "deferred" for grp_mobilebay /
    grp_pascagoula).  Same approach as build_charleston_dashboard.py.
  * WIND HEIGHTS: wind_nbm reports 10 m and 30 m.  Per the product owner the
    dashboard shows ONE height at a time through a visible `height_m` dropdown
    (default 10 m) rather than repeating a section per height (the Mobile Bay
    row-repeat pattern).  Every wind query keys off ${height_m:raw}, and the
    wind panel/stat TITLES include the selected height so the choice is always
    visible.
  * TIME RANGES: dashboard default range is now -> now+7d (the wind horizon,
    matching Gator).  Each forecast chart additionally pins its own window via
    the panel-level `timeFrom` override -- visibility to "+24h" (fog_1 only
    runs 36 h out) and wind to "+7d".  Grafana resolves a leading "+" to
    {from: now, to: now+N} and renders a "Next ..." badge.
  * SECTION ORDER (revised 2026-10-29): the Visibility section sits ABOVE the
    Wind section.  It leads because visibility is the only product all four
    forecast points carry, so the section that is always populated is never
    preceded by an empty one.  (This reverses the initial Wind-first layout,
    which was modelled on Mobile Bay/Charleston but put Sea Buoy's empty wind
    chart at the top of the dashboard.)
  * `probvis15` is the probability that visibility < 1.5 nm (IFR threshold) --
    see db/migrations/20260317000001_create_forecast_data.sql.  The Mobile Bay
    template labels this field "P(vis <= 1.0 nmi)", which is a mislabel; this
    dashboard uses the correct 1.5 nmi threshold (same fix as Charleston).
  * ONE combined "Forecast by Location" table (bottom of the dashboard) instead
    of a visibility-only table: it reports, per location, the latest visibility
    plus wind speed and direction at BOTH 10 m and 30 m side by side.  The table
    deliberately ignores the `height_m` dropdown -- showing both heights is its
    entire point.  It reuses the Mobile Bay table panel (styling, cell colouring,
    direction octant mappings) and swaps in a single hand-written query, because
    no existing template joins visibility with two wind heights in one row.
  * KNOWN DATA GAP: "Channel Islands Sea Buoy" has visibility (fog_1) but NO
    rows at all in wind_nbm.  Rather than hide the wind section (conditional
    panel visibility is Enterprise-only, and hiding it would leave the customer
    wondering where wind went) the wind chart carries `noValue` text naming the
    three points that do carry wind, and the wind tiles show "n/a".  This is why
    the Visibility section leads the dashboard: it is the one product every
    forecast point has.
  * Dashboard timezone is "utc" (matching the Gator/Charleston references); the
    "Current Time" tile renders in the selected location's timezone via
    `$location_tz`, and the header shows the live location + coordinates.
  * No observation data is plotted (wind_nbm has 690 obs_wspd_kt rows at 10 m,
    but customer-facing dashboards stay forecast-only).
  * WIND BARBS (added 2026-11-02, customer request): a strip of vector
    arrowheads sits directly under the wind chart, one per 6-hourly sample,
    each rotated to the exact forecast bearing.  Per the customer, the chart's
    dashed "predicted wind direction" line was REMOVED when the barbs went in
    (the same choice Manson made): the strip is the direction cue, and the
    chart keeps a tooltip-only direction series so hovering a time still
    reports the bearing.  This is the same renderer the Manson dashboard uses --
    ECharts ARROW STRIP imported from manson_wind_tide_layout (single source of
    truth for the drawing JS and the grid calibration), panel type
    volkovlabs-echarts-panel.
    CONSEQUENCE: this dashboard now REQUIRES the "Business Charts" plugin
    (volkovlabs-echarts-panel), installed declaratively via GF_INSTALL_PLUGINS
    in docker-compose.grafana.yml.  Without it the panel renders
    "Panel plugin not found".
    The arrow query reuses the SAME runs/covering/selected_run selection as the
    chart above it, so the arrows and the plotted speed line always describe
    one coherent model run at the selected height.

Usage (from supabase/docker/):
    python3 scripts/build_hueneme_dashboard.py
"""
import copy
import json
from pathlib import Path

# The wind-direction arrow strip ("wind barbs") is imported from the Manson
# layout module rather than duplicated: it is the proven ECharts renderer, and
# ECHARTS_ARROW_JS already bakes in the GRID_LEFT/GRID_RIGHT calibration that
# lines its plot box up with a full-width (w=24) uPlot chart above it.
from manson_wind_tide_layout import ECHARTS_ARROW_JS

DASHBOARDS = (
    Path(__file__).resolve().parents[1]
    / "volumes" / "grafana" / "provisioning" / "dashboards"
)
GATOR = DASHBOARDS / "groups" / "grp_gator" / "wind_tide.json"
MOBILEBAY = DASHBOARDS / "groups" / "grp_mobilebay" / "wind_visibility.json"
OUT = DASHBOARDS / "groups" / "grp_hueneme" / "wind_visibility.json"

GID = "grp_hueneme"
DISPLAY_NAME = "Port Hueneme Forecasts"
WIND_MODEL = "wind_nbm"
VISIBILITY_MODEL = "fog_1"

# Legacy height assumed when an older ingestion run wrote height_m NULL
# (Gator convention: 10 m).
LEGACY_WIND_HEIGHT_M = 10
DEFAULT_WIND_HEIGHT_M = 10

# Fixed forward windows advertised by each section, set as panel-level time
# overrides.  Grafana resolves a leading "+" to {from: now, to: now+N}.
VISIBILITY_WINDOW = "+24h"
WIND_WINDOW = "+7d"

WIND_ROW_TITLE = "Wind Forecast (Next 7 Days)"
VISIBILITY_ROW_TITLE = "Visibility Forecast (Next 24 Hours)"

# Empty-state text.  "Channel Islands Sea Buoy" is a visibility-only forecast
# point (wind_nbm has no rows for it), so the wind panels must explain the gap
# instead of rendering a bare "No data".  Grafana's per-field `noValue` option
# is honoured by the time series and stat panels on 12.4.1, which is the only
# OSS-supported way to do this -- conditional panel visibility is a Grafana
# Enterprise feature and this deployment is unlicensed OSS.
WIND_NO_VALUE_TEXT = (
    "No wind forecast for this location \u2014 wind is forecast for the "
    "Channel Islands Lighthouse, Dock 1 East and Dock 2 West"
)
WIND_TILE_NO_VALUE_TEXT = "n/a"

# Fixed value font size for the big-number tiles (see Charleston notes):
# Grafana's "auto" text mode sizes each tile independently.
STAT_VALUE_SIZE = 28
STAT_TIME_VALUE_SIZE = 20

# ---------------------------------------------------------------------------
# Panel ids.  Copied panels keep their source ids where that does not collide
# (Gator wind 1/2/100/101/102, Mobile Bay visibility 1/2/3/4 -> renumbered to
# 10/20/11/12 because id 1 and 2 are already taken by the wind section).
# id 200 is reserved for the Tropical Cyclone panel (update_tc_dashboard_panel.py).
# ---------------------------------------------------------------------------
ID_TITLE = 150
ID_CURRENT_TIME = 100
ID_WIND_SPEED = 2
ID_WIND_DIRECTION = 101
ID_WIND_GUSTS = 102
ID_ROW_WIND = 900
ID_WIND_FORECAST = 1
ID_ARROW_STRIP = 151
ID_ROW_VISIBILITY = 901
ID_VIS_FORECAST = 10
ID_VIS_PROBABILITY = 11
ID_VIS_BY_LOCATION = 12
ID_CURRENT_VIS = 20

# Source group ids to rewrite to grp_hueneme in every copied string.
_GROUP_REWRITES = [("grp_gator", GID), ("grp_mobilebay", GID)]
# Model placeholders: the Gator wind panels hardcode 'wind_nbm'; the Mobile Bay
# visibility panels use the '$model' placeholder.
_WIND_MODEL_REWRITES = [("model = 'wind_nbm'", "model = '$wind_model'")]
_VIS_MODEL_REWRITES = [("model = '$model'", "model = '$visibility_model'")]

# ---------------------------------------------------------------------------
# Wind forecast SQL (Gator's panel query, with a robust run selection).
#
# Gator's original selection only accepts a run whose last forecast timestamp is
# >= $__timeTo().  With the 7-day window pinned below, the newest wind_nbm run
# (168 h horizon) ends ~2 h BEFORE now+7d, so no candidate run ever qualified
# and the chart rendered "No data".  Selected run is therefore:
#   1. the newest of the last 3 runs that does cover $__timeTo(), else
#   2. the newest run available.
# Column shape/output is otherwise identical to Gator's panel (speed mean +
# lb/ub band on the left axis, direction wrapped by fn_wrap_directions() on the
# right axis), so the copied fieldConfig/overrides still apply.
# ---------------------------------------------------------------------------
_HEIGHT_CLAUSE = (
    "(height_m = ${height_m:raw} OR (height_m IS NULL AND ${height_m:raw} = "
    f"{LEGACY_WIND_HEIGHT_M}))"
)

# Direction is NOT drawn as a line any more (2026-11-02): the barb strip below
# the chart is the direction cue, matching Manson.  winddir_tooltip survives as
# an axis-hidden, zero-width series so hovering a time still reports the bearing
# (with the compass octant mappings already attached to that override), and
# fn_wrap_directions() is no longer needed -- it only existed to stop the visible
# line drawing a full-height spike across the 359 deg -> 0 deg wrap.
WIND_FORECAST_SQL = f"""WITH runs AS (
  SELECT DISTINCT startdt
  FROM forecast_data
  WHERE startdt <= $__timeFrom()
    AND locname = '$location'
    AND group_id = '{GID}'
    AND model = '$wind_model'
    AND {_HEIGHT_CLAUSE}
    AND windspdmean IS NOT NULL
  ORDER BY startdt DESC
  LIMIT 3
),
covering AS (
  SELECT r.startdt
  FROM runs r
  WHERE (
    SELECT MAX(f.forecastdtutc)
    FROM forecast_data f
    WHERE f.group_id = '{GID}'
      AND f.model = '$wind_model'
      AND f.locname = '$location'
      AND f.startdt = r.startdt
      AND (f.height_m = ${{height_m:raw}} OR (f.height_m IS NULL AND ${{height_m:raw}} = {LEGACY_WIND_HEIGHT_M}))
      AND f.windspdmean IS NOT NULL
  ) >= $__timeTo()
  ORDER BY r.startdt DESC
  LIMIT 1
),
selected_run AS (
  SELECT COALESCE(
    (SELECT startdt FROM covering),
    (SELECT startdt FROM runs ORDER BY startdt DESC LIMIT 1)
  ) AS startdt
),
src AS (
  SELECT
    forecastdtutc AS "time",
    windspdmean AS windspdmean,
    windspdlb AS windspdlb,
    windspdub AS windspdub,
    winddirmean
  FROM forecast_data
  WHERE
    windspdmean IS NOT NULL
    AND locname = '$location'
    AND group_id = '{GID}'
    AND model = '$wind_model'
    AND {_HEIGHT_CLAUSE}
    AND startdt = (SELECT startdt FROM selected_run)
)
SELECT
  src."time",
  src.windspdmean,
  src.windspdlb,
  src.windspdub,
  (MOD(MOD(src.winddirmean::numeric, 360) + 360, 360))::float AS winddir_tooltip
FROM src
ORDER BY src."time\""""

# ---------------------------------------------------------------------------
# Wind-direction barbs: one bearing per 6-hourly sample, drawn as a vector
# arrowhead rotated to the exact bearing (not snapped to 8 compass points).
#
# The runs/covering/selected_run CTEs are IDENTICAL to WIND_FORECAST_SQL above,
# so the strip always annotates the same model run at the same height as the
# chart it sits under.  Hour filtering (% 6) keeps one barb per 6 hours so the
# 7-day strip stays legible at full width.
# ---------------------------------------------------------------------------
ARROW_DEG_SQL = f"""WITH runs AS (
  SELECT DISTINCT startdt
  FROM forecast_data
  WHERE startdt <= $__timeFrom()
    AND locname = '$location'
    AND group_id = '{GID}'
    AND model = '$wind_model'
    AND {_HEIGHT_CLAUSE}
    AND windspdmean IS NOT NULL
  ORDER BY startdt DESC
  LIMIT 3
),
covering AS (
  SELECT r.startdt
  FROM runs r
  WHERE (
    SELECT MAX(f.forecastdtutc)
    FROM forecast_data f
    WHERE f.group_id = '{GID}'
      AND f.model = '$wind_model'
      AND f.locname = '$location'
      AND f.startdt = r.startdt
      AND (f.height_m = ${{height_m:raw}} OR (f.height_m IS NULL AND ${{height_m:raw}} = {LEGACY_WIND_HEIGHT_M}))
      AND f.windspdmean IS NOT NULL
  ) >= $__timeTo()
  ORDER BY r.startdt DESC
  LIMIT 1
),
selected_run AS (
  SELECT COALESCE(
    (SELECT startdt FROM covering),
    (SELECT startdt FROM runs ORDER BY startdt DESC LIMIT 1)
  ) AS startdt
),
src AS (
  SELECT
    forecastdtutc,
    MOD(MOD(winddirmean::numeric, 360) + 360, 360) AS winddir
  FROM forecast_data
  WHERE
    winddirmean IS NOT NULL
    AND locname = '$location'
    AND group_id = '{GID}'
    AND model = '$wind_model'
    AND {_HEIGHT_CLAUSE}
    AND startdt = (SELECT startdt FROM selected_run)
)
SELECT
  src.forecastdtutc AS "time",
  ROUND(src.winddir::numeric, 1)::float AS dir
FROM src
WHERE EXTRACT(HOUR FROM src.forecastdtutc AT TIME ZONE 'UTC')::int % 6 = 0
ORDER BY 1"""


def build_arrow_strip(y: int) -> dict:
    """ECharts strip of vector arrowheads rotated to the forecast bearing."""
    return {
        "datasource": {"type": "postgres", "uid": "supabase-postgres"},
        "description": (
            "Wind direction every 6 hours as a vector arrowhead rotated to the "
            "exact bearing at the selected height. Each arrow points in the "
            "direction the wind blows FROM (meteorological convention). "
            "Rendered with Apache ECharts."
        ),
        "gridPos": {"h": 3, "w": 24, "x": 0, "y": y},
        "id": ID_ARROW_STRIP,
        "options": {
            "editorMode": "code",
            "getOption": ECHARTS_ARROW_JS,
            "renderer": "canvas",
        },
        "targets": [
            {
                "datasource": {"type": "postgres", "uid": "supabase-postgres"},
                "editorMode": "code",
                "format": "time_series",
                "rawQuery": True,
                "rawSql": ARROW_DEG_SQL,
                "refId": "A",
            }
        ],
        "title": "",
        "type": "volkovlabs-echarts-panel",
    }

# ---------------------------------------------------------------------------
# Header text panel: group-level title + the live selected location/coords.
# ---------------------------------------------------------------------------
TITLE_HTML = (
    '<div style="padding:2px 6px;">'
    '<div style="font-size:30px;font-weight:700;line-height:1.25;'
    'color:#3274D9;">Port Hueneme, California</div>'
    '<div style="font-size:15px;margin-top:4px;color:rgba(128,128,128,0.95);">'
    "${location:raw} forecast point &middot; ${location_coords:raw}"
    "</div></div>"
)

# ---------------------------------------------------------------------------
# Template variables
# ---------------------------------------------------------------------------
WIND_MODEL_SQL = (
    "SELECT DISTINCT model FROM forecast_data "
    f"WHERE windspdmean IS NOT NULL AND group_id = '{GID}' ORDER BY 1"
)
VISIBILITY_MODEL_SQL = (
    "SELECT DISTINCT model FROM forecast_data "
    f"WHERE vismean IS NOT NULL AND group_id = '{GID}' ORDER BY 1"
)
LOCATION_SQL = (
    "SELECT DISTINCT locname FROM forecast_data "
    f"WHERE group_id = '{GID}' "
    "AND (vismean IS NOT NULL OR windspdmean IS NOT NULL) ORDER BY 1"
)

# Height list for the selected location.  Keyed off windspdmean (NOT windspd,
# which is NULL for grp_hueneme) — the Gator/Mobile Bay templates key off
# windspd and would return an empty list here.
_HEIGHT_FILTER = (
    "windspdmean IS NOT NULL AND locname = '$location' "
    f"AND group_id = '{GID}' AND model = '$wind_model'"
)
HEIGHT_SQL = (
    "WITH RECURSIVE __h AS (\n"
    f"  SELECT (SELECT MIN(f.height_m) FROM forecast_data f WHERE ({_HEIGHT_FILTER}) AND f.height_m IS NOT NULL) AS v\n"
    "  UNION ALL\n"
    f"  SELECT (SELECT MIN(f.height_m) FROM forecast_data f WHERE ({_HEIGHT_FILTER}) AND f.height_m IS NOT NULL AND f.height_m > __h.v)\n"
    "  FROM __h WHERE __h.v IS NOT NULL\n"
    "), __vals AS (\n"
    "  SELECT v AS height_m FROM __h WHERE v IS NOT NULL\n"
    "  UNION\n"
    f"  SELECT {LEGACY_WIND_HEIGHT_M} AS height_m WHERE EXISTS (SELECT 1 FROM forecast_data f WHERE ({_HEIGHT_FILTER}) AND f.height_m IS NULL)\n"
    ")\n"
    "SELECT height_m FROM __vals ORDER BY 1"
)
# One table for the whole site: latest visibility plus wind at BOTH heights.
# Deliberately independent of the $height_m dropdown (the point of the table is
# to show 10 m and 30 m side by side).
BY_LOCATION_SQL = """WITH vis AS (
  SELECT DISTINCT ON (locname)
    locname,
    timestamp AS vis_time,
    vismean
  FROM forecast_data
  WHERE
    vismean IS NOT NULL
    AND group_id = '{gid}'
    AND model = '$visibility_model'
    AND timestamp <= NOW()::TIMESTAMPTZ
  ORDER BY locname, timestamp DESC
), wind AS (
  SELECT DISTINCT ON (locname, height_m)
    locname,
    height_m,
    timestamp AS wind_time,
    windspdmean,
    (MOD(MOD(winddirmean::numeric, 360) + 360, 360))::float AS winddirmean
  FROM forecast_data
  WHERE
    windspdmean IS NOT NULL
    AND group_id = '{gid}'
    AND model = '$wind_model'
    AND height_m IN (10, 30)
    AND timestamp <= NOW()::TIMESTAMPTZ
  ORDER BY locname, height_m, timestamp DESC, startdt DESC NULLS LAST
), locs AS (
  SELECT locname FROM vis
  UNION
  SELECT locname FROM wind
)
SELECT
  l.locname AS "Location",
  GREATEST(v.vis_time, w10.wind_time, w30.wind_time) AS "Last Updated",
  v.vismean AS "Visibility (nmi)",
  w10.windspdmean AS "Wind 10 m (kn)",
  w10.winddirmean AS "Dir 10 m",
  w30.windspdmean AS "Wind 30 m (kn)",
  w30.winddirmean AS "Dir 30 m"
FROM locs l
LEFT JOIN vis v ON v.locname = l.locname
LEFT JOIN wind w10 ON w10.locname = l.locname AND w10.height_m = 10
LEFT JOIN wind w30 ON w30.locname = l.locname AND w30.height_m = 30
ORDER BY l.locname""".format(gid=GID)

LOCATION_TZ_SQL = (
    "SELECT COALESCE("
    f"(SELECT timezone FROM public.forecast_locations WHERE group_id = '{GID}' "
    "AND locname = '$location' LIMIT 1), "
    f"(SELECT default_timezone FROM public.customer_groups WHERE group_id = '{GID}'), "
    "'UTC')"
)
# NOTE: 'FM99990.0000' (not the 'FM00.0000' used by build_charleston_dashboard.py)
# — Port Hueneme's longitude is -119.2, and 'FM00.0000' only provides two
# integer digits, so a three-digit longitude renders as "##.####".
COORDS_SQL = (
    "SELECT\n"
    "  to_char(abs(latitude), 'FM99990.0000') || '\u00b0' || "
    "CASE WHEN latitude >= 0 THEN 'N' ELSE 'S' END\n"
    "  || ', ' ||\n"
    "  to_char(abs(longitude), 'FM99990.0000') || '\u00b0' || "
    "CASE WHEN longitude >= 0 THEN 'E' ELSE 'W' END\n"
    "FROM public.forecast_locations\n"
    f"WHERE group_id = '{GID}' AND locname = '$location'\n"
    "LIMIT 1"
)


def _load(path: Path) -> dict:
    with open(path) as fh:
        return json.load(fh)


def panel_by_id(dashboard: dict, panel_id: int) -> dict:
    """Deep-copy a top-level panel out of a source dashboard by id."""
    for panel in dashboard.get("panels", []):
        if panel.get("id") == panel_id:
            return copy.deepcopy(panel)
    raise KeyError(f"panel id {panel_id} not found in source dashboard")


def rewrite_strings(obj, replacements: list[tuple[str, str]]) -> None:
    """Apply literal replacements to every string in a nested structure."""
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
    """A plain (non-repeating, non-collapsible) section divider row."""
    return {
        "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
        "id": panel_id,
        "panels": [],
        "title": title,
        "type": "row",
    }


def pin_time_window(panel: dict, span: str) -> None:
    """Pin a panel to a fixed FORWARD window (e.g. "+24h", "+7d").

    Grafana's rangeutil treats a range string whose first character is '+' as a
    FUTURE span, so "+24h" resolves to {from: 'now', to: 'now+24h'}.  A pinned
    panel ignores the dashboard time picker and renders a "Next ..." badge.
    """
    panel["timeFrom"] = span
    panel["timeShift"] = None
    panel["hideTimeOverride"] = False


def set_stat_text_size(panel: dict, value_size: int = STAT_VALUE_SIZE) -> None:
    """Force a fixed value font size on a big-number tile."""
    options = panel.setdefault("options", {})
    options["textMode"] = "value"
    options["text"] = {"valueSize": value_size}


def _column_override(name: str, properties: list[dict]) -> dict:
    return {
        "matcher": {"id": "byName", "options": name},
        "properties": properties,
    }


def build_by_location_table(
    source_panel: dict, direction_mappings: list[dict]
) -> dict:
    """Combine Mobile Bay's by-location table with both wind heights.

    The cloned panel supplies the house table styling (header, cell height,
    colour-background cells); the SQL and the column overrides are replaced.
    """
    panel = copy.deepcopy(source_panel)
    panel["title"] = "Forecast by Location"
    panel["description"] = (
        "Latest forecast at every Port Hueneme point: visibility plus wind "
        "speed and direction at 10 m and 30 m. Ignores the Height dropdown."
    )
    panel["targets"] = [panel["targets"][0]]
    panel["targets"][0]["rawSql"] = BY_LOCATION_SQL

    visibility = [
        {"id": "unit", "value": "nmi"},
        {"id": "decimals", "value": 1},
        {
            "id": "thresholds",
            "value": {
                "mode": "absolute",
                "steps": [
                    {"color": "red", "value": None},
                    {"color": "yellow", "value": 0.5},
                    {"color": "green", "value": 1.5},
                ],
            },
        },
        {
            "id": "custom.cellOptions",
            "value": {"type": "color-background", "mode": "gradient"},
        },
        {"id": "custom.width", "value": 150},
    ]
    speed = [
        {"id": "unit", "value": "velocityknot"},
        {"id": "decimals", "value": 1},
        {
            "id": "thresholds",
            "value": {
                "mode": "absolute",
                "steps": [
                    {"color": "green", "value": None},
                    {"color": "yellow", "value": 15},
                    {"color": "red", "value": 25},
                ],
            },
        },
        {
            "id": "custom.cellOptions",
            "value": {"type": "color-background", "mode": "gradient"},
        },
        {"id": "custom.width", "value": 145},
    ]
    direction = [
        {"id": "unit", "value": "degree"},
        {"id": "decimals", "value": 0},
        {"id": "mappings", "value": copy.deepcopy(direction_mappings)},
        {"id": "custom.align", "value": "center"},
        {"id": "custom.width", "value": 110},
    ]

    panel["fieldConfig"]["overrides"] = [
        _column_override("Location", [{"id": "custom.width", "value": 260}]),
        _column_override(
            "Last Updated",
            [
                {"id": "unit", "value": "dateTimeAsLocal"},
                {"id": "custom.width", "value": 200},
            ],
        ),
        _column_override("Visibility (nmi)", visibility),
        _column_override("Wind 10 m (kn)", speed),
        _column_override("Dir 10 m", direction),
        _column_override("Wind 30 m (kn)", speed),
        _column_override("Dir 30 m", direction),
    ]
    panel.setdefault("options", {})["sortBy"] = [
        {"displayName": "Location", "desc": False}
    ]
    return panel


def build_templating() -> dict:
    pg = {"type": "postgres", "uid": "supabase-postgres"}

    def query_var(name, label, sql, current=None, hide=2, refresh=2, include_all=False):
        var = {
            "datasource": pg,
            "definition": sql,
            "hide": hide,
            "includeAll": include_all,
            "multi": False,
            "name": name,
            "options": [],
            "query": sql,
            "refresh": refresh,
            "regex": "",
            "sort": 0 if name != "height_m" else 1,
            "type": "query",
            "label": label,
        }
        if current is not None:
            var["current"] = {"text": str(current), "value": str(current)}
        return var

    return {
        "list": [
            query_var("wind_model", "Wind Model", WIND_MODEL_SQL, WIND_MODEL),
            query_var(
                "visibility_model",
                "Visibility Model",
                VISIBILITY_MODEL_SQL,
                VISIBILITY_MODEL,
            ),
            # Visible dropdown so the customer can switch forecast point.
            query_var(
                "location", "Location", LOCATION_SQL, "Channel Islands Lighthouse", hide=0
            ),
            # Visible dropdown for the two wind heights wind_nbm reports.
            query_var(
                "height_m",
                "Height (m)",
                HEIGHT_SQL,
                DEFAULT_WIND_HEIGHT_M,
                hide=0,
            ),
            query_var(
                "location_tz",
                "Location Timezone",
                LOCATION_TZ_SQL,
                "America/Los_Angeles",
            ),
            query_var("location_coords", "Location Coordinates", COORDS_SQL),
        ]
    }


def main() -> None:
    gator = _load(GATOR)
    mobilebay = _load(MOBILEBAY)

    # ---------------------------------------------------------- wind panels
    title_panel = build_title_panel()
    current_time = panel_by_id(gator, ID_CURRENT_TIME)
    wind_forecast = panel_by_id(gator, ID_WIND_FORECAST)
    wind_speed = panel_by_id(gator, ID_WIND_SPEED)
    wind_direction = panel_by_id(gator, ID_WIND_DIRECTION)
    wind_gusts = panel_by_id(gator, ID_WIND_GUSTS)

    # ---------------------------------------------------- visibility panels
    current_vis = panel_by_id(mobilebay, 2)
    vis_forecast = panel_by_id(mobilebay, 1)
    vis_probability = panel_by_id(mobilebay, 3)
    vis_by_location = panel_by_id(mobilebay, 4)

    wind_panels = [current_time, wind_speed, wind_direction, wind_gusts, wind_forecast]
    visibility_panels = [current_vis, vis_forecast, vis_probability, vis_by_location]
    # ------------------------------------------------------- string rewrites
    # group_id first (source dashboards hardcode their own group), then the
    # model placeholder each half of the dashboard uses.
    for panel in [title_panel, *wind_panels, *visibility_panels]:
        rewrite_strings(panel, _GROUP_REWRITES)
    for panel in wind_panels:
        rewrite_strings(panel, _WIND_MODEL_REWRITES)
    for panel in visibility_panels:
        rewrite_strings(panel, _VIS_MODEL_REWRITES)

    # ------------------------------------------------------------- ids/titles
    current_time["id"] = ID_CURRENT_TIME
    wind_forecast["id"] = ID_WIND_FORECAST
    wind_speed["id"] = ID_WIND_SPEED
    wind_direction["id"] = ID_WIND_DIRECTION
    wind_gusts["id"] = ID_WIND_GUSTS
    current_vis["id"] = ID_CURRENT_VIS
    vis_forecast["id"] = ID_VIS_FORECAST
    vis_probability["id"] = ID_VIS_PROBABILITY
    vis_by_location["id"] = ID_VIS_BY_LOCATION

    # Robust run selection: Gator's original subquery only accepts a run that
    # reaches $__timeTo(), which the 7-day pinned window never satisfies.
    wind_forecast["targets"][0]["rawSql"] = WIND_FORECAST_SQL

    # The visible direction line is replaced by the barb strip below the chart
    # (matching Manson).  Its three wrap-safe series are gone from the SQL, so
    # their field overrides must go too -- otherwise Grafana would fall back to
    # default line styling if a column of that name ever reappeared.  The
    # axis-hidden `winddir_tooltip` override is deliberately kept: it is what
    # makes hovering a time still report the predicted bearing.
    wind_forecast["fieldConfig"]["overrides"] = [
        o
        for o in wind_forecast["fieldConfig"]["overrides"]
        if not (
            o.get("matcher", {}).get("id") == "byName"
            and o["matcher"].get("options")
            in {"winddirmean", "winddirmean_sm1", "winddirmean_sp1"}
        )
    ]


    # Height-aware titles: the dropdown only changes the queries, so the
    # selected height must be part of the panel titles.
    wind_forecast["title"] = "Wind Forecast (${height_m} m)"
    wind_forecast["description"] = (
        "Wind speed forecast (kt) with upper/lower bounds at ${height_m} m. "
        "Predicted wind direction is shown as the arrows in the strip directly "
        "below the chart (and in this panel's tooltip)."
    )
    wind_speed["title"] = "Wind Speed (${height_m}m)"
    wind_speed["description"] = (
        "Most recent speed at-or-before now (${height_m} m)."
    )
    wind_direction["title"] = "Direction (${height_m}m)"
    wind_direction["description"] = (
        "Most recent direction at-or-before now (${height_m} m)."
    )
    wind_gusts["title"] = "Gusts (${height_m}m)"
    wind_gusts["description"] = (
        "Most recent gusts at-or-before now (${height_m} m)."
    )

    # Sea Buoy is visibility-only: say so rather than showing a blank chart.
    wind_forecast["fieldConfig"]["defaults"]["noValue"] = WIND_NO_VALUE_TEXT
    for tile in (wind_speed, wind_direction, wind_gusts):
        tile["fieldConfig"]["defaults"]["noValue"] = WIND_TILE_NO_VALUE_TEXT
    # The speed/gust tiles colour their BACKGROUND from thresholds, so the
    # no-value state would otherwise inherit the base step's green and read as
    # "all good".  Making the base step transparent and re-adding the original
    # colour as an explicit step at 0 keeps "n/a" neutral while every real value
    # (speeds are >= 0) still lands on the original green/yellow/red scale.
    for tile in (wind_speed, wind_gusts):
        steps = tile["fieldConfig"]["defaults"]["thresholds"]["steps"]
        if steps and steps[0].get("value") is None:
            base_colour = steps[0]["color"]
            steps[0]["color"] = "transparent"
            steps.insert(1, {"color": base_colour, "value": 0})

    # probvis15 is the < 1.5 nm IFR threshold; fix the Mobile Bay mislabel.
    for override in vis_probability.get("fieldConfig", {}).get("overrides", []):
        if override.get("matcher", {}).get("options") == "probvis15":
            for prop in override.get("properties", []):
                if prop.get("id") == "displayName":
                    prop["value"] = "P(vis < 1.5 nmi)"

    # One site-wide table: visibility + wind at both heights side by side.
    by_location = build_by_location_table(
        vis_by_location, wind_direction["fieldConfig"]["defaults"]["mappings"]
    )
    rewrite_strings(by_location, _GROUP_REWRITES)
    by_location["id"] = ID_VIS_BY_LOCATION

    current_vis["description"] = (
        "Most recent visibility at-or-before now for the selected location."
    )

    # --------------------------------------------------------- panel windows
    # The stat tiles and the by-location table stay point-in-time, so only the
    # forecast charts are pinned to their section's advertised horizon.
    pin_time_window(wind_forecast, WIND_WINDOW)
    pin_time_window(vis_forecast, VISIBILITY_WINDOW)
    pin_time_window(vis_probability, VISIBILITY_WINDOW)

    # ------------------------------------------------------- tile typography
    set_stat_text_size(current_time, STAT_TIME_VALUE_SIZE)
    set_stat_text_size(current_vis)
    set_stat_text_size(wind_speed)
    set_stat_text_size(wind_direction)
    set_stat_text_size(wind_gusts)

    # ------------------------------------------------------------- grid layout
    # 24-column grid:
    #   y=0   header title (h=4)
    #   y=4   slim tile row (h=3): Current Time | Current Visibility |
    #         Wind Speed | Direction | Gusts
    #   y=7   "Visibility Forecast (Next 24 Hours)" row header
    #   y=8   Visibility Forecast chart, +24h (h=9)
    #   y=17  Probability of Reduced Visibility, +24h (h=9)
    #   y=26  "Wind Forecast (Next 7 Days)" row header
    #   y=27  Wind Forecast chart, +7d (h=12)
    #   y=39  Wind direction barbs, +7d (h=3) -- directly under the chart
    #   y=42  Forecast by Location table (h=7) -- visibility + 10 m + 30 m wind
    #
    # Visibility leads: it is the one product every forecast point has (Sea Buoy
    # is visibility-only), so the section that always has data is never below an
    # empty one.
    title_panel["gridPos"] = {"h": 4, "w": 24, "x": 0, "y": 0}
    # The wind tiles carry the height in their titles, so they need 5 columns
    # of width; at w=4 Grafana truncates "Wind Speed (10m)".
    for panel, x, w in (
        (current_time, 0, 4),
        (current_vis, 4, 5),
        (wind_speed, 9, 5),
        (wind_direction, 14, 5),
        (wind_gusts, 19, 5),
    ):
        panel["gridPos"] = {"h": 3, "w": w, "x": x, "y": 4}
    vis_forecast["gridPos"] = {"h": 9, "w": 24, "x": 0, "y": 8}
    vis_probability["gridPos"] = {"h": 9, "w": 24, "x": 0, "y": 17}
    wind_forecast["gridPos"] = {"h": 12, "w": 24, "x": 0, "y": 27}
    arrow_strip = build_arrow_strip(y=39)
    by_location["gridPos"] = {"h": 7, "w": 24, "x": 0, "y": 42}

    panels = [
        title_panel,
        # slim tile row
        current_time,
        current_vis,
        wind_speed,
        wind_direction,
        wind_gusts,
        # visibility (next 24 hours) -- leads because every point has visibility
        build_row_panel(ID_ROW_VISIBILITY, VISIBILITY_ROW_TITLE, y=7),
        vis_forecast,
        vis_probability,
        # wind (next 7 days) -- Sea Buoy has no wind product, hence the noValue text
        build_row_panel(ID_ROW_WIND, WIND_ROW_TITLE, y=26),
        wind_forecast,
        arrow_strip,
        by_location,
    ]

    # ----------------------------------------------------- dashboard assembly
    dashboard = {
        "annotations": copy.deepcopy(mobilebay["annotations"]),
        "description": (
            "Wind and visibility forecast data for Port Hueneme Forecasts "
            "(Channel Islands Lighthouse, Dock 1 East, Dock 2 West, Sea Buoy). "
            "Wind is available at 10 m and 30 m. Customer-facing dashboard; "
            "no observation data."
        ),
        "editable": False,
        "fiscalYearStartMonth": 0,
        "graphTooltip": 1,
        "id": None,
        "links": [],
        "panels": panels,
        "refresh": "5m",
        "schemaVersion": 39,
        "tags": ["customer", "port hueneme", "wind", "visibility", "combined"],
        "templating": build_templating(),
        "time": {"from": "now", "to": "now+7d"},
        "timepicker": {},
        "timezone": "utc",
        "title": f"{DISPLAY_NAME} \u2014 Wind & Visibility Forecast",
        "uid": f"wind_visibility-{GID}",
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
