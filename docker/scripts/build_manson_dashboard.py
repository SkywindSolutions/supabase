#!/usr/bin/env python3
"""
Build groups/grp_manson/wind_tide.json from the proven Gator wind_tide.json
production dashboard.

Reuse strategy (per task: reuse proven patterns, verify correctness):
  - Gator's wind_tide.json is itself derived from the Hertz template (via
    build_gator_dashboard.py) and is the closest match to Manson's data
    profile (single-product wind+tide combined dashboard, thunderstorm +
    sea-state panels included, wind_nbm model, kt-native display).
  - Verified in DB (2026-08-24): grp_manson has the SAME data profile as
    grp_gator for every panel in the Gator dashboard:
      * wind_nbm  (windspdmean/lb/ub, winddirmean) — 4,890 rows, height 10
      * wind_nbm.pot (thunderstorm) — 2,458 rows
      * gfs_wave  (htsgw/perpw/dirpw sea state) — 49 rows
      * tide_blend (tidemean/lb/ub, datum MSL ft) — 10,973 rows
    (grp_manson additionally has tide_nbm/tide_astro, which the wind+tide
    dashboard does not query — no extra panels needed.)
  - No rainfall (qpf6h/12h/24h are NULL — Hertz-specific), no gust column,
    no hail columns for grp_manson — matching gator.
  - Single location: "Manson Vermilion" (locid 8766072, Vermilion Bay LA),
    timezone America/Chicago.
  - No Location Coordinates panel (matches gator; coordinates_display=false).
  - Wind Forecast direction axis: 8-point compass value-mappings
    (N/NE/E/SE/S/SW/W/NW) inherited from the Gator template — the h=12 panel
    height makes uPlot tick every 50 deg, which the octant mappings label
    exactly (see build_gator_dashboard.py for the transform).

  - Once the base dashboard is assembled it is handed to
    `manson_wind_tide_layout.apply_wind_tide_layout()`, which applies the layout
    Manson reviewed and accepted on 2026-10-08: a detailed location title, the
    stat tiles collapsed into one slim row, a matching 7-day x-axis on wind and
    tide, and the ECharts wind-direction arrow strip.  That module documents the
    details, including why the arrow strip needs the Business Charts plugin.
    NOTE: the arrow strip means this dashboard now requires that plugin.
"""
import copy
import json
import sys
from pathlib import Path

from manson_wind_tide_layout import apply_wind_tide_layout

GATOR = Path(__file__).resolve().parents[1] / "volumes" / "grafana" / "provisioning" / "dashboards" / "groups" / "grp_gator" / "wind_tide.json"
OUT = Path(__file__).resolve().parents[1] / "volumes" / "grafana" / "provisioning" / "dashboards" / "groups" / "grp_manson" / "wind_tide.json"

GID = "grp_manson"

# Hidden template variable used only to label the tide y-axis.  Reads the
# DISPLAY datum from the presentation view so the label matches the values
# (grp_manson resolves to 'MLLW' via forecast_locations.metadata ->
# vertical_datum; migration 20261012000001_manson_mllw_vertical_datum).
DATUM_SQL = (
    "SELECT DISTINCT tide_datum "
    "FROM public.v_forecast_data_display "
    "WHERE locname = '$location' AND tide_datum IS NOT NULL "
    "LIMIT 1"
)


def main() -> None:
    with open(GATOR) as fh:
        d = json.load(fh)

    # ------------------------------------------------------------ group id
    # Replace EVERY grp_gator reference (panel SQL, variable queries, etc.)
    # with grp_manson.
    def walk_replace(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, str):
                    obj[k] = v.replace("grp_gator", GID)
                else:
                    walk_replace(v)
        elif isinstance(obj, list):
            for v in obj:
                walk_replace(v)

    walk_replace(d)

    # ------------------------------------------------------------- metadata
    d["uid"] = "wind_tide-grp_manson"
    d["title"] = "Manson Forecasts \u2014 Wind & Tide Forecast"
    d["description"] = (
        "Wind, Tide, and Sea State forecast data for Manson Construction "
        "locations (Manson Vermilion). Customer-facing dashboard with a "
        "detailed location title, slim data tiles, a matching 7-day x-axis on "
        "wind and tide, and a wind-direction arrow strip."
    )
    d["tags"] = ["customer", "manson", "wind", "tide", "combined"]
    d["refresh"] = "5m"
    d["timezone"] = "utc"
    d["time"] = {"from": "now", "to": "now+7d"}
    d["version"] = 1

    # ------------------------------------------------ variable defaults
    for var in d.get("templating", {}).get("list", []):
        name = var.get("name")
        if name == "model":
            # same model as gator — wind_nbm verified for manson
            var["current"] = {"text": "wind_nbm", "value": "wind_nbm"}
        if name == "location":
            # single location
            var["current"] = {"text": "Manson Vermilion", "value": "Manson Vermilion"}
        if name == "location_tz":
            # America/Chicago (Vermilion Bay, LA) — fallback via
            # forecast_locations/customer_groups lookup already in place
            var["current"] = {"text": "America/Chicago", "value": "America/Chicago"}
        if name == "datum":
            # Manson displays tide heights in MLLW (MLLW = MSL + 1.19 ft), so the
            # label next to the tide y-axis must name the DISPLAY datum, not the
            # storage datum.  The inherited Gator query read forecast_data.datum
            # (the storage datum, always 'MSL'), which would have kept the axis
            # reading "ft, MSL" even though the values were converted.
            # Read tide_datum from the display view instead: it resolves
            # display_vertical_datum -> storage_vertical_datum -> forecast_data.datum,
            # so the label stays correct even if the vertical-datum metadata is
            # removed later.  (Same pattern as grp_boynton/tide.json.)
            var["definition"] = DATUM_SQL
            var["query"] = DATUM_SQL
            var["current"] = {"text": "MLLW", "value": "MLLW"}

    # ------------------------------------------------ display-name overrides
    # The customer-facing location name must appear in tables/dropdowns while
    # SQL filters stay on the real locname.  Mirror the generator's
    # _patch_cte_display_names pattern for the Tide by Location table.
    for p in d["panels"]:
        if p.get("title") == "Tide by Location":
            for t in p.get("targets", []):
                sql = t.get("rawSql", "")
                sql = sql.replace(
                    'b.locname AS "Location",',
                    "COALESCE("
                    "(SELECT g2.metadata->'display_name_overrides'->>b.locname "
                    "FROM public.customer_groups g2 "
                    f"WHERE g2.group_id = '{GID}' "
                    "AND g2.metadata ? 'display_name_overrides'), "
                    "b.locname"
                    ') AS "Location",',
                )
                t["rawSql"] = sql

    # --------------------------------------------------------- footer/back
    # Gator has no footer; keep as-is (no home.json for Manson either).

    # ----------------------------------------------------- sea state forecast
    # Replace the three single-value sea-state stat panels (ids 104/105/106)
    # with one full-width hybrid time-series panel showing the GFS Wave
    # forecast evolution over the NEXT 24 HOURS:
    #
    #   - htsgw  Significant Wave Height (ft)     -> left y-axis (line)
    #   - perpw  Primary Wave Period (s)          -> right y-axis (line)
    #   - dirpw  Primary Wave Direction (°)       -> tooltip-only (compass +
    #                                                  exact degrees) at each
    #                                                  hovered forecast time
    #
    # Display units are metadata-driven: the query reads the converted
    # htsgw_display column from public.v_forecast_data_display, whose unit
    # comes from public.forecast_unit_preferences
    # (grp_manson / sea_state_wave_height -> ft / lengthft,
    # migration 20260906000001).  Canonical storage remains metres.  Period (s)
    # and direction (deg) are not lengths and stay as-is.
    #
    # Direction is returned twice, both as axis-hidden tooltip-only series
    # (the proven Wind Forecast pattern: axisPlacement=hidden, lineWidth=0,
    # showPoints=never, hideFrom.legend=true, hideFrom.tooltip=false).  The
    # compass copy carries 8-point octant range mappings; the degrees copy
    # carries unit=degree and decimals=0.  They never render geometry, never
    # take axis space, and stay out of the legend, but DO appear at each
    # hovered time in the panel tooltip.
    #
    # The panel is pinned to a forward 24-hour window with the native
    # panel-level time override: timeFrom="+24h" — Grafana's describeTextRange
    # treats a string whose FIRST character is '+' as a FUTURE span, resolving
    # it to {from: 'now', to: 'now+24h', display: 'Next 24 hours'} (verified
    # against Grafana v12.4.1 rangeutil.ts: `const isLast = expr.indexOf('+')
    # !== 0;` and the standard option {from:'now', to:'now+24h'}).  Using
    # "now+24h" would instead invert to a trailing "Last 24 hours" window.
    # The global dashboard range stays [now, now+7d]; only this panel
    # resolves its queries to [now, now+24h].
    #
    # Model-run semantics (one coherent run, never mixing startdt):
    #   - GFS Wave is a 3-hourly cycle (00/03/06/...Z).  The canonical
    #     forecast-valid column is forecastdtutc; startdt is the model-run
    #     init time.
    #   - We select the LATEST run whose startdt <= now (real, already-
    #     initialised run) that has at least one non-null htsgw value.  When
    #     the updated (48h) ingestion is deployed this selects the current
    #     run and shows the full next-24 hours.  Until then the run only
    #     carries ~7 hours (fhr 0..6, verified in DB 2026-09-06) so the panel
    #     honestly shows those hours and stops.
    #   - The panel window uses [$__timeFrom(), $__timeTo()) which, because
    #     the panel is pinned to "+24h", resolves to [now, now+24h) — the
    #     boundary is exclusive-of-the-25th-hour, and $__timeFrom() is the
    #     panel-pinned "now" (not the trailing last-7d query time).  Two
    #     sided so no accidental 25-hour window and no trailing history.
    #   - NULLs are preserved per-variable (no row dropped just because one
    #     of htsgw/perpw/dirpw is NULL at that hour) and nothing is
    #     interpolated or aggregated.
    #
    # Layout: full width (w=24), h=11 like the Tide Forecast chart; the Sea
    # State row keeps id 901 and position; Tide panels shift down by 8
    # (3 old stats + 1 row = 11 - 3 old stat height).
    COMPASS_BANDS = [
        (0, 25, "N"),
        (25, 75, "NE"),
        (75, 125, "E"),
        (125, 175, "SE"),
        (175, 225, "S"),
        (225, 275, "SW"),
        (275, 325, "W"),
        (325, 360, "NW"),
    ]

    SEA_STATE_QUERY = f"""WITH selected_run AS (
  SELECT MAX(s.startdt) AS startdt
  FROM (
    SELECT DISTINCT startdt
    FROM public.v_forecast_data_display
    WHERE startdt <= $__timeFrom()
      AND locname = '$location'
      AND group_id = '{GID}'
      AND model = 'gfs_wave'
      AND htsgw IS NOT NULL
  ) s
)
SELECT
  forecastdtutc AS "time",
  ROUND(htsgw_display::numeric, 1)  AS "htsgw_ft",
  ROUND(perpw_display::numeric, 1)  AS "perpw",
  MOD(MOD(dirpw_display::numeric, 360) + 360, 360) AS "dirpw_compass",
  MOD(MOD(dirpw_display::numeric, 360) + 360, 360) AS "dirpw_deg"
FROM public.v_forecast_data_display
WHERE
  locname = '$location'
  AND group_id = '{GID}'
  AND model = 'gfs_wave'
  AND startdt = (SELECT startdt FROM selected_run)
  AND forecastdtutc >= $__timeFrom()
  AND forecastdtutc < $__timeTo()
  AND (htsgw IS NOT NULL OR perpw IS NOT NULL OR dirpw IS NOT NULL)
ORDER BY 1"""

    def _compass_mappings():
        return [
            {
                "type": "range",
                "options": {"from": lo, "to": hi, "result": {"text": label}},
            }
            for lo, hi, label in COMPASS_BANDS
        ]

    sea_state_panels = [p for p in d["panels"] if p.get("id") in (104, 105, 106)]
    for p in sea_state_panels:
        d["panels"].remove(p)

    def _tooltip_only_overrides(field, display_name, unit=None, decimals=None, mappings=None):
        props = [
            {"id": "displayName", "value": display_name},
            {"id": "min", "value": 0},
            {"id": "max", "value": 360},
            {"id": "color", "value": {"mode": "fixed", "fixedColor": "orange"}},
            {"id": "custom.axisPlacement", "value": "hidden"},
            {"id": "custom.lineWidth", "value": 0},
            {"id": "custom.showPoints", "value": "never"},
            {
                "id": "custom.hideFrom",
                "value": {"legend": True, "tooltip": False, "viz": False},
            },
        ]
        if unit:
            props.append({"id": "unit", "value": unit})
        if decimals is not None:
            props.append({"id": "decimals", "value": decimals})
        if mappings:
            props.append({"id": "mappings", "value": mappings})
        return {"matcher": {"id": "byName", "options": field}, "properties": props}

    sea_state_forecast_panel = {
        "datasource": {"type": "postgres", "uid": "supabase-postgres"},
        "description": (
            "GFS Wave sea-state forecast evolution over the next 24 hours: "
            "Significant Wave Height (ft, left), Primary Wave Period (s, right), "
            "and Primary Wave Direction (compass + degrees in the tooltip) at "
            "each forecast hour."
        ),
        "fieldConfig": {
            "defaults": {
                "color": {"mode": "palette-classic"},
                "custom": {
                    "axisBorderShow": False,
                    "axisCenteredZero": False,
                    "axisColorMode": "text",
                    "axisLabel": "Wave Height (ft)",
                    "axisPlacement": "auto",
                    "barAlignment": 0,
                    "barWidthFactor": 0.6,
                    "drawStyle": "line",
                    "fillOpacity": 0,
                    "gradientMode": "none",
                    "hideFrom": {"legend": False, "tooltip": False, "viz": False},
                    "insertNulls": False,
                    "lineInterpolation": "linear",
                    "lineWidth": 2,
                    "pointSize": 5,
                    "scaleDistribution": {"type": "linear"},
                    "showPoints": "auto",
                    "spanNulls": False,
                    "stacking": {"group": "A", "mode": "none"},
                    "thresholdsStyle": {"mode": "off"},
                },
                "mappings": [],
                "thresholds": {
                    "mode": "absolute",
                    "steps": [{"color": "green", "value": None}],
                },
                "unit": "lengthft",
            },
            "overrides": [
                {
                    "matcher": {"id": "byName", "options": "htsgw_ft"},
                    "properties": [
                        {"id": "displayName", "value": "Wave Height (ft)"},
                        # NOTE: deliberately NO explicit "decimals" here. Grafana derives
                        # y-axis label precision from the axis tick increment, so a narrow
                        # ft range (e.g. 0.5-0.9 ft at ~0.05 ft ticks) stays distinct.
                        # Hard-coding decimals=1 was coarser than the tick step and rendered
                        # duplicate labels ("0.5 ft, 0.5 ft, 0.6 ft, 0.6 ft, ...").
                        {"id": "unit", "value": "lengthft"},
                        {"id": "color", "value": {"mode": "fixed", "fixedColor": "blue"}},
                        {"id": "custom.axisPlacement", "value": "left"},
                        {"id": "custom.axisLabel", "value": "Wave Height (ft)"},
                        {"id": "custom.lineStyle", "value": {"fill": "solid"}},
                        {"id": "custom.lineWidth", "value": 2},
                        {"id": "custom.fillOpacity", "value": 0},
                    ],
                },
                {
                    "matcher": {"id": "byName", "options": "perpw"},
                    "properties": [
                        {"id": "displayName", "value": "Wave Period (s)"},
                        {"id": "decimals", "value": 1},
                        {"id": "unit", "value": "s"},
                        {"id": "color", "value": {"mode": "fixed", "fixedColor": "green"}},
                        {"id": "custom.axisPlacement", "value": "right"},
                        {"id": "custom.axisLabel", "value": "Wave Period (s)"},
                        {"id": "custom.lineStyle", "value": {"dash": [6, 6], "fill": "dash"}},
                        {"id": "custom.lineWidth", "value": 2},
                        {"id": "custom.fillOpacity", "value": 0},
                    ],
                },
                _tooltip_only_overrides(
                    "dirpw_compass",
                    "Wave Direction (compass)",
                    decimals=0,
                    mappings=_compass_mappings(),
                ),
                _tooltip_only_overrides(
                    "dirpw_deg", "Wave Direction (°)", unit="degree", decimals=0
                ),
            ],
        },
        "gridPos": {"h": 11, "w": 24, "x": 0, "y": 14},
        "id": 104,
        "options": {
            "legend": {"calcs": [], "displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "none"},
        },
        "targets": [
            {
                "datasource": {"type": "postgres", "uid": "supabase-postgres"},
                "editorMode": "code",
                "format": "time_series",
                "rawQuery": True,
                "rawSql": SEA_STATE_QUERY,
                "refId": "A",
            }
        ],
        "timeFrom": "+24h",
        "timeShift": None,
        "hideTimeOverride": False,
        "title": "Sea State Forecast (Next 24 Hours)",
        "type": "timeseries",
    }

    # Insert the chart panel immediately after the Sea State row, and shift the
    # Tide row + all downstream panels down by 8 grid units (old 3x3 stat block
    # at y=14..16, new 11-high chart at y=14..24; 11 - 3 = 8).
    sea_row_index = next(i for i, p in enumerate(d["panels"]) if p.get("id") == 901)
    d["panels"].insert(sea_row_index + 1, sea_state_forecast_panel)

    tide_row_y = None
    for p in d["panels"]:
        if p.get("id") == 902:
            tide_row_y = p["gridPos"]["y"]
            break
    for p in d["panels"]:
        if p.get("gridPos", {}).get("y", 0) > tide_row_y or (p.get("gridPos", {}).get("y", 0) == tide_row_y and p.get("id") != 901 and p.get("id") != 104):
            p["gridPos"]["y"] += 8

    # ------------------------------------------- Manson layout stage (2026-10-08)
    # Detailed location title, slim tile row, matching 7-day x-axis, and the
    # ECharts wind-direction arrow strip.  Kept in its own module because it is
    # large and self-contained; it owns no dashboard-level metadata.
    panels = apply_wind_tide_layout(d)

    # --------------------------------------------------------- write out
    d["panels"] = panels

    with open(OUT, "w") as fh:
        json.dump(d, fh, indent=2)
        fh.write("\n")

    print(f"Wrote {OUT}")
    print(f"  panels: {len(d['panels'])}")
    for p in d["panels"]:
        g = p.get("gridPos", {})
        print(
            f"    id={p.get('id')} y={g.get('y')} x={g.get('x')} w={g.get('w')} h={g.get('h')} "
            f"{p.get('type')} title={p.get('title')!r}"
        )


if __name__ == "__main__":
    sys.exit(main())