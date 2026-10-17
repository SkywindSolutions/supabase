#!/usr/bin/env python3
"""
Build groups/grp_charleston/tide_visibility.json — the Charleston Forecasts
tide + visibility dashboard.

Reuse strategy (per the task: combine two proven customer dashboards):
  * TIDE portion  <- groups/grp_manson/wind_tide.json
    Manson is the reference "hardened" tide dashboard:
      - tide panels read public.v_forecast_data_display (unit conversion +
        vertical-datum offset applied at presentation time), so the y-axis
        label `${datum}` and the values always agree;
      - the run-selection subquery is scoped to one model run via startdt
        (never mixing runs);
      - the "Current Tide" tile interpolates between the bracketing samples of
        the selected run, so it is correct between hourly points.
    The wind/sea-state/arrow panels are NOT carried over — Charleston has no
    wind or sea-state product on this dashboard.
  * VISIBILITY portion <- groups/grp_mobilebay/wind_visibility.json
    Mobile Bay is the reference visibility dashboard (Visibility Forecast,
    Current Visibility, Probability of Reduced Visibility, Visibility by
    Location), all reading forecast_data.vismean / vislb / visub / probvis15.

Verified against the DB on 2026-10-15 (docker exec supabase-db psql):
  * grp_charleston / "Charleston Forecasts", default_timezone America/New_York,
    customer_groups.metadata = {} (no display-name overrides, no feature flags).
  * 3 locations, all America/New_York with coordinates:
      Charleston Harbor          (locid 8665530)
      Charleston Harbor Offshore (locid 9990074)
      Cooper River               (locid 9990075)
  * tide_blend — 336 hourly points/run, hourly runs, 14-day horizon, datum
    MLLW, stored units ft.  (tide_nbm is also MLLW; tide_astro is mixed
    MSL/MLLW and is only an astronomical reference.)
    => the "The tide forecast data should be in MLLW" requirement is satisfied
       by tide_blend, and v_forecast_data_display reports tide_datum = 'MLLW'
       with a zero datum offset (tidemean == tidemean_display).
  * fog_1 — vismean / vismedian / vislb / visub / probvis15 populated, units
    nmi, 36 hourly points/run.  forecastdtutc == timestamp for both models, so
    `timestamp` is the correct x-axis.  (model_1 carries nbmvis only and is not
    used by these panels.)
  * No wind, thunderstorm, hail or sea-state requirement.

DESIGN NOTES / DEVIATIONS
  * TWO model variables: `tide_model` (default tide_blend) and
    `visibility_model` (default fog_1), both hidden.  A single `$model` cannot
    work here because the tide and visibility panels query different models.
    This is the split that scripts/default_models.json flags as "deferred" for
    the grp_mobilebay / grp_pascagoula combined dashboards.
  * TIME RANGES (per product owner): the dashboard default range stays
    now -> now+7d, and each forecast chart additionally pins its own window via
    the panel-level `timeFrom` override -- visibility to "+24h" (Next 24 hours)
    and tide to "+7d" (Next 7 days).  Grafana resolves a leading "+" to
    {from: now, to: now+N} and renders a "Next ..." badge, so each section
    advertises its own horizon wherever the dashboard time picker is set.
  * SECTION ORDER (customer preference): the Visibility section sits ABOVE the
    Tide section.
  * The "Tide Forecast Data" table is pinned to the same next-7-days window as
    the chart above it, and its query is bounded with `$__timeFilter(forecastdtutc)`.
    The parent Manson panel returns the model's entire run (~14 days), so
    without both the pin and the bound the table listed twice the horizon the
    chart draws.
  * The top-row stat tiles use a FIXED value font size.  Grafana's default
    "auto" text mode scales each value to fit its own tile, so the Current
    Tide and Current Visibility tiles rendered at visibly different sizes.
  * The header tile shows a group-level title ("Charleston, South Carolina")
    plus the live `${location}` and `${location_coords}`, because the group has
    three forecast points and a single hardcoded long location name (the
    Manson pattern) would be wrong for two of them.
  * `probvis15` is the probability that visibility < 1.5 nm (IFR threshold) —
    see db/migrations/20260317000001_create_forecast_data.sql.  The Mobile Bay
    template labels this field "P(vis <= 1.0 nmi)", which is a mislabel; this
    dashboard uses the correct 1.5 nmi threshold.  The other visibility
    dashboards still carry the old label.
  * Dashboard timezone is "utc" (matching the Manson tide reference); the
    "Current Time" tile and the tide table header label themselves explicitly
    via `$location_tz` / `${__timezone}`.

Usage (from supabase/docker/):
    python3 scripts/build_charleston_dashboard.py
"""
import copy
import json
from pathlib import Path

DASHBOARDS = (
    Path(__file__).resolve().parents[1]
    / "volumes" / "grafana" / "provisioning" / "dashboards"
)
MANSON = DASHBOARDS / "groups" / "grp_manson" / "wind_tide.json"
MOBILEBAY = DASHBOARDS / "groups" / "grp_mobilebay" / "wind_visibility.json"
CUSTOMER_TIDE = DASHBOARDS / "customer" / "tide.json"
OUT = DASHBOARDS / "groups" / "grp_charleston" / "tide_visibility.json"

GID = "grp_charleston"
DISPLAY_NAME = "Charleston Forecasts"
TIDE_MODEL = "tide_blend"
VISIBILITY_MODEL = "fog_1"

# Fixed forward windows advertised by each section, set as panel-level time
# overrides.  Grafana resolves a leading "+" to {from: now, to: now+N}.
VISIBILITY_WINDOW = "+24h"
TIDE_WINDOW = "+7d"

# Section divider titles.  Each mirrors the forecast window its charts pin to.
VISIBILITY_ROW_TITLE = "Visibility Forecast (Next 24 Hours)"
TIDE_ROW_TITLE = "Tide Forecast (Next 7 Days)"

# Fixed value font size for the big-number tiles.  Grafana's "auto" text mode
# scales each value to fit its own tile, so two tiles holding values of
# different length ("4.46 ft" vs "5.40 nmi") render at different sizes.
# A single fixed size keeps the row uniform and cannot clip longer values.
STAT_VALUE_SIZE = 28

# ---------------------------------------------------------------------------
# Panel ids.  Reused ids are kept where a panel is copied verbatim from its
# source dashboard; new ids (20 = Current Visibility, 11 = Tide by Location,
# 900/901 = section rows) are chosen so nothing collides.  id 200 is reserved
# for the Tropical Cyclone panel (update_tc_dashboard_panel.py).
# ---------------------------------------------------------------------------
ID_TITLE = 150
ID_CURRENT_TIME = 100
ID_CURRENT_TIDE = 13
ID_CURRENT_VIS = 20
ID_ROW_TIDE = 900
ID_TIDE_FORECAST = 10
ID_TIDE_BY_LOCATION = 11
ID_TIDE_DATA = 12
ID_ROW_VISIBILITY = 901
ID_VIS_FORECAST = 1
ID_VIS_PROBABILITY = 3
ID_VIS_BY_LOCATION = 4

# Source group ids to rewrite to grp_charleston in every copied string.
_GROUP_REWRITES = [("grp_manson", GID), ("grp_mobilebay", GID)]
# Model placeholders: the tide panels hardcode 'tide_blend' (Manson pattern);
# the visibility panels use the Mobile Bay '$model' placeholder.
_TIDE_MODEL_REWRITES = [("model = 'tide_blend'", "model = '$tide_model'")]
_VIS_MODEL_REWRITES = [("model = '$model'", "model = '$visibility_model'")]

# ---------------------------------------------------------------------------
# SQL for the "Tide by Location" table.  The generated customer tide template
# interpolates the current height per location; this version pins the run
# (tide_blend keeps ~14 overlapping hourly runs in the table, so a startdt
# filter is required) and reads the display view so the Datum column and the
# values are both MLLW/display-unit correct.
# ---------------------------------------------------------------------------
TIDE_BY_LOCATION_SQL = """WITH latest_run AS (
  SELECT startdt
  FROM public.forecast_data
  WHERE startdt <= NOW()::TIMESTAMPTZ
    AND group_id = 'grp_charleston'
    AND model = '$tide_model'
    AND tidemean IS NOT NULL
  ORDER BY startdt DESC
  LIMIT 1
),
nearest_points AS (
  SELECT
    locname,
    tide_datum,
    timestamp,
    tidemean_display,
    LEAD(timestamp) OVER (PARTITION BY locname ORDER BY timestamp) AS next_timestamp,
    LEAD(tidemean_display) OVER (PARTITION BY locname ORDER BY timestamp) AS next_tidemean
  FROM public.v_forecast_data_display
  WHERE
    tidemean_display IS NOT NULL
    AND group_id = 'grp_charleston'
    AND model = '$tide_model'
    AND startdt = (SELECT startdt FROM latest_run)
),
interpolated AS (
  SELECT
    locname AS "Location",
    NOW()::TIMESTAMPTZ AS "Current Time",
    CASE
      WHEN next_timestamp IS NULL THEN tidemean_display
      WHEN NOW()::TIMESTAMPTZ >= next_timestamp THEN next_tidemean
      ELSE tidemean_display + (next_tidemean - tidemean_display)
        * EXTRACT(EPOCH FROM (NOW()::TIMESTAMPTZ - timestamp))
        / NULLIF(EXTRACT(EPOCH FROM (next_timestamp - timestamp)), 0)
    END AS "Predicted Value",
    tide_datum AS "Datum",
    ROW_NUMBER() OVER (PARTITION BY locname ORDER BY timestamp DESC) AS row_num
  FROM nearest_points
  WHERE timestamp <= NOW()::TIMESTAMPTZ
)
SELECT
  "Location",
  "Current Time",
  "Predicted Value",
  "Datum"
FROM interpolated
WHERE row_num = 1
ORDER BY "Location\""""

# ---------------------------------------------------------------------------
# Header text panel: group-level title + the live selected location/coords.
# ---------------------------------------------------------------------------
TITLE_HTML = (
    '<div style="padding:2px 6px;">'
    '<div style="font-size:30px;font-weight:700;line-height:1.25;'
    'color:#3274D9;">Charleston, South Carolina</div>'
    '<div style="font-size:15px;margin-top:4px;color:rgba(128,128,128,0.95);">'
    "${location:raw} forecast point &middot; ${location_coords:raw}"
    "</div></div>"
)

# ---------------------------------------------------------------------------
# Hidden template variables
# ---------------------------------------------------------------------------
TIDE_MODEL_SQL = (
    "SELECT DISTINCT model FROM forecast_data "
    f"WHERE tidemean IS NOT NULL AND group_id = '{GID}' ORDER BY 1"
)
VISIBILITY_MODEL_SQL = (
    "SELECT DISTINCT model FROM forecast_data "
    f"WHERE vismean IS NOT NULL AND group_id = '{GID}' ORDER BY 1"
)
LOCATION_SQL = (
    "SELECT DISTINCT locname FROM forecast_data "
    f"WHERE group_id = '{GID}' AND (tidemean IS NOT NULL OR vismean IS NOT NULL) "
    "ORDER BY 1"
)
LOCATION_TZ_SQL = (
    "SELECT COALESCE("
    f"(SELECT timezone FROM public.forecast_locations WHERE group_id = '{GID}' "
    "AND locname = '$location' LIMIT 1), "
    f"(SELECT default_timezone FROM public.customer_groups WHERE group_id = '{GID}'), "
    "'UTC')"
)
# Read the DISPLAY datum from the presentation view so the y-axis label matches
# the values (grp_charleston resolves to 'MLLW' for tide_blend).
DATUM_SQL = (
    "SELECT DISTINCT tide_datum "
    "FROM public.v_forecast_data_display "
    "WHERE locname = '$location' AND tide_datum IS NOT NULL "
    "LIMIT 1"
)
COORDS_SQL = (
    "SELECT\n"
    "  to_char(abs(latitude), 'FM00.0000') || '\u00b0' || "
    "CASE WHEN latitude >= 0 THEN 'N' ELSE 'S' END\n"
    "  || ', ' ||\n"
    "  to_char(abs(longitude), 'FM00.0000') || '\u00b0' || "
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
    """Pin a timeseries panel to a fixed FORWARD window (e.g. "+24h", "+7d").

    Grafana's rangeutil treats a range string whose first character is '+' as a
    FUTURE span, so "+24h" resolves to {from: 'now', to: 'now+24h'}.  Using
    "now+24h" instead would invert to a trailing "Last 24 hours" window.  A
    pinned panel ignores the dashboard time picker and renders a "Next ..."
    badge in its header, so the section always shows its advertised horizon.
    """
    panel["timeFrom"] = span
    panel["timeShift"] = None
    panel["hideTimeOverride"] = False


def set_stat_text_size(panel: dict, value_size: int = STAT_VALUE_SIZE) -> None:
    """Force a fixed value font size on a big-number tile.

    Grafana's default ``textMode: auto`` scales the value to fit the tile, so
    tiles holding values of different length render at different sizes.  Setting
    ``textMode: value`` plus an explicit ``text.valueSize`` makes every tile in
    the row render identically.
    """
    options = panel.setdefault("options", {})
    options["textMode"] = "value"
    options["text"] = {"valueSize": value_size}


def build_templating() -> dict:
    """Template variables shared by the tide and visibility panels."""
    pg = {"type": "postgres", "uid": "supabase-postgres"}

    def query_var(name, label, sql, current=None, hide=2, refresh=2):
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
        if current is not None:
            var["current"] = {"text": current, "value": current}
        return var

    return {
        "list": [
            query_var("tide_model", "Tide Model", TIDE_MODEL_SQL, TIDE_MODEL),
            query_var(
                "visibility_model",
                "Visibility Model",
                VISIBILITY_MODEL_SQL,
                VISIBILITY_MODEL,
            ),
            # Visible dropdown so the customer can switch forecast point.
            query_var("location", "Location", LOCATION_SQL, "Charleston Harbor", hide=0),
            query_var(
                "location_tz",
                "Location Timezone",
                LOCATION_TZ_SQL,
                "America/New_York",
            ),
            query_var("datum", "Datum", DATUM_SQL, "MLLW", refresh=1),
            query_var("location_coords", "Location Coordinates", COORDS_SQL),
        ]
    }


def main() -> None:
    manson = _load(MANSON)
    mobilebay = _load(MOBILEBAY)
    customer_tide = _load(CUSTOMER_TIDE)

    # ---------------------------------------------------------- tide panels
    title_panel = build_title_panel()
    current_time = panel_by_id(manson, ID_CURRENT_TIME)
    current_tide = panel_by_id(manson, ID_CURRENT_TIDE)
    tide_forecast = panel_by_id(manson, ID_TIDE_FORECAST)
    tide_data = panel_by_id(manson, ID_TIDE_DATA)

    # ---------------------------------------------------- visibility panels
    current_vis = panel_by_id(mobilebay, 2)
    vis_forecast = panel_by_id(mobilebay, 1)
    vis_probability = panel_by_id(mobilebay, 3)
    vis_by_location = panel_by_id(mobilebay, 4)

    # ------------------------------------------------- tide by location table
    tide_by_location = panel_by_id(customer_tide, 4)

    tide_panels = [current_time, current_tide, tide_forecast, tide_data]
    visibility_panels = [current_vis, vis_forecast, vis_probability, vis_by_location]

    # ------------------------------------------------------- string rewrites
    # group_id first (source dashboards hardcode their own group), then the
    # model placeholder each half of the dashboard uses.
    for panel in [title_panel, *tide_panels, *visibility_panels, tide_by_location]:
        rewrite_strings(panel, _GROUP_REWRITES)
    for panel in tide_panels:
        rewrite_strings(panel, _TIDE_MODEL_REWRITES)
    for panel in visibility_panels:
        rewrite_strings(panel, _VIS_MODEL_REWRITES)

    # ------------------------------------------------------------- ids/titles
    title_panel["id"] = ID_TITLE
    current_time["id"] = ID_CURRENT_TIME
    current_tide["id"] = ID_CURRENT_TIDE
    current_vis["id"] = ID_CURRENT_VIS
    tide_forecast["id"] = ID_TIDE_FORECAST
    tide_by_location["id"] = ID_TIDE_BY_LOCATION
    tide_data["id"] = ID_TIDE_DATA
    vis_forecast["id"] = ID_VIS_FORECAST
    vis_probability["id"] = ID_VIS_PROBABILITY
    vis_by_location["id"] = ID_VIS_BY_LOCATION

    # Tide by Location: replace the template SQL with the run-pinned, display
    # view version validated against grp_charleston.
    tide_by_location["targets"][0]["rawSql"] = TIDE_BY_LOCATION_SQL
    tide_by_location["description"] = (
        "Current tide height at each Charleston forecast point, interpolated "
        "between the bracketing samples of the latest model run. Heights are "
        "relative to the display datum shown in the Datum column."
    )

    # probvis15 is the < 1.5 nm IFR threshold; fix the Mobile Bay mislabel.
    for override in vis_probability.get("fieldConfig", {}).get("overrides", []):
        if override.get("matcher", {}).get("options") == "probvis15":
            for prop in override.get("properties", []):
                if prop.get("id") == "displayName":
                    prop["value"] = "P(vis < 1.5 nmi)"

    # --------------------------------------------------------- panel windows
    # Each section advertises its own forecast window regardless of the
    # dashboard time picker: visibility = next 24 hours, tide = next 7 days.
    # The Current Tide / Current Visibility tiles and the by-location tables
    # stay point-in-time, so they are NOT pinned.
    pin_time_window(vis_forecast, VISIBILITY_WINDOW)
    pin_time_window(vis_probability, VISIBILITY_WINDOW)
    pin_time_window(tide_forecast, TIDE_WINDOW)

    # "Tide Forecast Data" must list exactly what the chart above it draws.  The
    # inherited Manson query returns the selected run in full (~14 days), so
    # bound it to the panel window; pinning that window to +7d keeps the table
    # and the chart showing the same seven days wherever the picker is set.
    tide_data_sql = tide_data["targets"][0]["rawSql"]
    head, sep, tail = tide_data_sql.rpartition("\nORDER BY 1")
    if not sep:
        raise SystemExit("Tide Forecast Data SQL: expected a trailing 'ORDER BY 1'")
    if "$__timeFilter(forecastdtutc)" not in tide_data_sql:
        tide_data["targets"][0]["rawSql"] = (
            head + "\n  AND $__timeFilter(forecastdtutc)" + sep + tail
        )
    pin_time_window(tide_data, TIDE_WINDOW)

    # ------------------------------------------------------- tile typography
    # One fixed value size for the data tiles so the row reads uniformly.
    set_stat_text_size(current_tide)
    set_stat_text_size(current_vis)

    # ------------------------------------------------------------- grid layout
    # Visibility section first (customer preference), tide section below it.
    # 24-column grid:
    #   y=0   header title (h=4)
    #   y=4   slim tile row (h=3): Current Time | Current Tide | Current Visibility
    #   y=7   "Visibility Forecast (Next 24 Hours)" row header
    #   y=8   Visibility Forecast chart, +24h (h=9)
    #   y=17  Probability of Reduced Visibility, +24h (h=9)
    #   y=26  Visibility by Location table (h=7)
    #   y=33  "Tide Forecast (Next 7 Days)" row header
    #   y=34  Tide Forecast chart, +7d (h=11)
    #   y=45  Tide by Location table (h=8)
    #   y=53  Tide Forecast Data table (h=9)
    title_panel["gridPos"] = {"h": 4, "w": 24, "x": 0, "y": 0}
    for panel, x in ((current_time, 0), (current_tide, 8), (current_vis, 16)):
        panel["gridPos"] = {"h": 3, "w": 8, "x": x, "y": 4}
    vis_forecast["gridPos"] = {"h": 9, "w": 24, "x": 0, "y": 8}
    vis_probability["gridPos"] = {"h": 9, "w": 24, "x": 0, "y": 17}
    vis_by_location["gridPos"] = {"h": 7, "w": 24, "x": 0, "y": 26}
    tide_forecast["gridPos"] = {"h": 11, "w": 24, "x": 0, "y": 34}
    tide_by_location["gridPos"] = {"h": 8, "w": 24, "x": 0, "y": 45}
    tide_data["gridPos"] = {"h": 9, "w": 24, "x": 0, "y": 53}

    panels = [
        title_panel,
        # slim tile row
        current_time,
        current_tide,
        current_vis,
        # visibility (next 24 hours) -- above the tide section per customer request
        build_row_panel(ID_ROW_VISIBILITY, VISIBILITY_ROW_TITLE, y=7),
        vis_forecast,
        vis_probability,
        vis_by_location,
        # tide (next 7 days)
        build_row_panel(ID_ROW_TIDE, TIDE_ROW_TITLE, y=33),
        tide_forecast,
        tide_by_location,
        tide_data,
    ]

    # ----------------------------------------------------- dashboard assembly
    dashboard = {
        "annotations": copy.deepcopy(manson["annotations"]),
        "description": (
            "Tide and visibility forecast data for Charleston Forecasts "
            "(Charleston Harbor, Charleston Harbor Offshore, Cooper River). "
            "Tide heights are relative to MLLW. Customer-facing dashboard; "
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
        "tags": ["customer", "charleston", "tide", "visibility", "combined"],
        "templating": build_templating(),
        "time": {"from": "now", "to": "now+7d"},
        "timepicker": {},
        "timezone": "utc",
        "title": f"{DISPLAY_NAME} \u2014 Tide & Visibility Forecast",
        "uid": f"tide_visibility-{GID}",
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
