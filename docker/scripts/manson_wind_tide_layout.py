#!/usr/bin/env python3
"""
Layout stage for the grp_manson (Manson Construction) wind + tide dashboard.

NOT runnable on its own -- build_manson_dashboard.py imports this module and
calls apply_wind_tide_layout(dashboard) on the dashboard it has just built from
the Gator template, before writing groups/grp_manson/wind_tide.json.

This stage applies the changes Manson reviewed and accepted on 2026-10-08:

  1. A detailed location title instead of the "nickname".
     -> A full-width Text panel at the very top shows the geographic name
        ("Outer Freshwater Bayou Channel, Vermilion Parish, Louisiana") with
        the ${location} variable + coordinates underneath.  The geographic
        name is hardcoded for now (the customer opted for "no DB change yet");
        the coordinates are read live from public.forecast_locations via the
        hidden ${location_coords} variable.

  2. Every chart shares the same 7-day x-axis.
     -> Dashboard range is now..now+7d.  Wind Forecast and Tide Forecast are
        promoted to full width (w=24) so all three charts line up on the same
        time width.  Sea State keeps its "+24h" override because gfs_wave only
        carries ~24-36 h of forecast (verified: gfs_wave MAX(forecastdtutc) is
        ~1.2 days out, wind_nbm/tide_blend carry 8/14 days).

  3. The data tiles take up much less room.
     -> The 7 stat panels that used to occupy a 6x12 block beside the wind
        chart (plus the standalone Current Tide stat) are collapsed into ONE
        slim full-width row (h=3) ABOVE the charts.

  4. Wind direction arrows instead of the direction line.
     -> The dashed orange "Predicted Wind Direction" line is removed from the
        wind chart (SQL no longer joins fn_wrap_directions; the axis-hidden
        winddir_tooltip series stays so hovering still shows the compass
        direction). A Business Charts (Apache ECharts) panel directly under the
        wind chart draws a VECTOR ARROWHEAD per 6-hourly sample, rotated to the
        exact bearing via `symbolRotate` (not snapped to 8 compass points).
        CONVENTION (customer chose this): the arrow points in the REPORTED
        compass direction, i.e. the direction the wind blows FROM
        (N wind -> up arrow). To flip to "points where the wind blows TO",
        subtract 180 in ECHARTS_ARROW_JS where `symbolRotate` is set.

        Requires the `volkovlabs-echarts-panel` plugin (auto-installed from the
        plugin catalog). Its plot box is pinned with grid.left/grid.right so it
        lines up with the native uPlot chart above - see GRID_LEFT/GRID_RIGHT.

Also applied:
  * The collapsible Wind / Sea State / Tide row dividers and the redundant
    "Tide by Location" table are removed (single location for grp_manson).
  * "Tide Forecast Data" table is kept.

PANEL IDS: the title panel is 150 and the arrow strip 151.  id 200 is RESERVED
for the Tropical Cyclone panel injected by update_tc_dashboard_panel.py
(TC_PANEL_ID) -- never allocate it here.

NOTE: the arrow strip means this dashboard now REQUIRES the Business Charts
plugin (volkovlabs-echarts-panel), installed via GF_INSTALL_PLUGINS in
docker-compose.grafana.yml.  Without it Grafana shows "Panel plugin not found".
"""
GID = "grp_manson"

# Hardcoded for now (customer opted for "no DB change yet").  Coordinates come
# from public.forecast_locations at render time.
LOCATION_LONG_NAME = "Outer Freshwater Bayou Channel, Vermilion Parish, Louisiana"

# ---------------------------------------------------------------------------
# Shared SQL fragment: pick the latest wind_nbm model run whose horizon reaches
# the end of the (7-day) dashboard window.  Semantically identical to the
# production Wind Forecast panel so the arrow strip and the chart always show
# the SAME model run.
# ---------------------------------------------------------------------------
RUN_SELECT = """    AND startdt = (
      SELECT s.startdt FROM (
        SELECT DISTINCT startdt
        FROM forecast_data
        WHERE startdt <= $__timeFrom()
          AND locname = '$location'
          AND group_id = 'grp_manson'
          AND model = 'wind_nbm'
          AND (height_m = ${height_m:raw} OR (height_m IS NULL AND ${height_m:raw} = 10))
          AND windspdmean IS NOT NULL
        ORDER BY startdt DESC
        LIMIT 3
      ) s
      WHERE (
        SELECT MAX(forecastdtutc) FROM forecast_data
        WHERE group_id = 'grp_manson'
          AND model = 'wind_nbm'
          AND locname = '$location'
          AND startdt = s.startdt
          AND (height_m = ${height_m:raw} OR (height_m IS NULL AND ${height_m:raw} = 10))
          AND windspdmean IS NOT NULL
      ) >= $__timeTo()
      ORDER BY s.startdt DESC
      LIMIT 1
    )"""

# Wind chart: speed + bounds + a tooltip-only direction series.  The
# fn_wrap_directions join from production is gone because the visible direction
# line is replaced by the arrow strip below the chart.
WIND_SQL = (
    """WITH src AS (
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
    AND group_id = 'grp_manson'
    AND model = 'wind_nbm'
    AND (height_m = ${height_m:raw} OR (height_m IS NULL AND ${height_m:raw} = 10))
"""
    + RUN_SELECT
    + """
)
SELECT
  src."time",
  src.windspdmean,
  src.windspdlb,
  src.windspdub,
  (MOD(MOD(src.winddirmean::numeric, 360) + 360, 360))::float AS winddir_tooltip
FROM src
ORDER BY src."time"
"""
)

# ---------------------------------------------------------------------------
# ECharts arrow strip (Business Charts plugin, `volkovlabs-echarts-panel`).
#
# Replaces the text-glyph State timeline: the direction is returned in DEGREES
# and ECharts draws a vector arrowhead with a per-point `symbolRotate`, so every
# arrow is rotated to its exact bearing (not snapped to 8 compass points).
#
# X-AXIS ALIGNMENT (the reason this panel needs calibrating): the native wind
# chart (uPlot) reserves a data-dependent width for its y-axis, and the State
# timeline reserved a ~112 px series-label gutter, which pushed the old arrow
# strip ~34 px (~4.5 h) right of the chart's plot area. Here the plot box is set
# explicitly:
#     grid.left  = wind plot-left inset   (measured: 95 - 17 = 78 px)
#     grid.right = wind plot-right inset  (measured: 1382 - 1367 = 15 px)
# Both panels sit in the same 24-column grid slot, so the insets stay constant
# at any panel width. GRID_LEFT/GRID_RIGHT below are the calibration knobs.
# ---------------------------------------------------------------------------
GRID_LEFT = 78
GRID_RIGHT = 15

ARROW_DEG_SQL = (
    """WITH src AS (
  SELECT
    forecastdtutc,
    MOD(MOD(winddirmean::numeric, 360) + 360, 360) AS winddir
  FROM forecast_data
  WHERE
    winddirmean IS NOT NULL
    AND locname = '$location'
    AND group_id = 'grp_manson'
    AND model = 'wind_nbm'
    AND (height_m = ${height_m:raw} OR (height_m IS NULL AND ${height_m:raw} = 10))
"""
    + RUN_SELECT
    + """
)
SELECT
  src.forecastdtutc AS "time",
  ROUND(src.winddir::numeric, 1)::float AS dir
FROM src
WHERE EXTRACT(HOUR FROM src.forecastdtutc AT TIME ZONE 'UTC')::int % 6 = 0
ORDER BY 1
"""
)

ECHARTS_ARROW_JS = (
    """const theme = context.grafana.theme;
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
// NOTE: do NOT use context.echarts.format.formatTime here. Its token engine leaves an
// unrecognised hour token literal, which rendered labels as "10/14 HH:00".
const pad2 = (n) => (n < 10 ? '0' : '') + n;
const fmtTime = (ms) => {
  const d = new Date(ms);
  return pad2(d.getUTCMonth() + 1) + '/' + pad2(d.getUTCDate()) + ' ' + pad2(d.getUTCHours()) + ':' + pad2(d.getUTCMinutes());
};
const pts = [];
for (let i = 0; i < times.length; i++) {
  const d = Number(dirs[i]);
  if (!isFinite(d)) continue;
  pts.push({ value: [times[i], 0.5], symbolRotate: d, deg: Math.round(((d % 360) + 360) % 360) });
}
return {
  animation: false,
  // Force UTC so the tick positions line up with the uPlot chart above, whose
  // x-axis uses the dashboard timezone (grp_manson = utc). If that timezone is
  // ever changed away from utc, this panel needs revisiting (ECharts can only do
  // UTC or browser-local, it cannot take an IANA timezone).
  useUTC: true,
  backgroundColor: 'transparent',
  grid: { left: """
    + str(GRID_LEFT)
    + """, right: """
    + str(GRID_RIGHT)
    + """, top: 2, bottom: 24, containLabel: false },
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
)


def build_echarts_arrow_panel(y):
    """ECharts strip of vector arrowheads rotated to the exact wind bearing."""
    return {
        "datasource": {"type": "postgres", "uid": "supabase-postgres"},
        "description": (
            "Wind direction every 6 hours as a vector arrowhead rotated to the "
            "exact bearing. Each arrow points in the direction the wind blows "
            "FROM (meteorological convention). Rendered with Apache ECharts."
        ),
        "gridPos": {"h": 3, "w": 24, "x": 0, "y": y},
        "id": ARROW_PANEL_ID,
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


# Coordinates for the title text panel, read live from forecast_locations.
COORDS_SQL = (
    "SELECT\n"
    "  to_char(abs(latitude), 'FM00.0000') || '\u00b0' || "
    "CASE WHEN latitude >= 0 THEN 'N' ELSE 'S' END\n"
    "  || ', ' ||\n"
    "  to_char(abs(longitude), 'FM00.0000') || '\u00b0' || "
    "CASE WHEN longitude >= 0 THEN 'E' ELSE 'W' END\n"
    "FROM public.forecast_locations\n"
    "WHERE group_id = 'grp_manson' AND locname = '$location'\n"
    "LIMIT 1"
)

TITLE_HTML = (
    '<div style="padding:2px 6px;">'
    '<div style="font-size:30px;font-weight:700;line-height:1.25;'
    'color:#3274D9;">' + LOCATION_LONG_NAME + "</div>"
    '<div style="font-size:15px;margin-top:4px;'
    'color:rgba(128,128,128,0.95);">'
    "${location:raw} forecast point &middot; ${location_coords:raw}"
    "</div></div>"
)

# ---------------------------------------------------------------------------
# Final grid layout (24-column Grafana grid):
#   y=0  text title (h=4)
#   y=4  slim tile row (h=3)  -- 7 stats across 24 columns
#   y=7  Wind Forecast (h=11)
#   y=18 Wind Direction arrows, state timeline (h=3)
#   y=21 Sea State Forecast, +24h (h=11)
#   y=32 Tide Forecast (h=11)
#   y=43 Tide Forecast Data table (h=9)
# ---------------------------------------------------------------------------
TILE_ROW = {
    100: (0, 4),   # Current Time
    2: (4, 3),     # Wind Speed
    102: (7, 3),   # Gusts
    101: (10, 3),  # Direction
    13: (13, 3),   # Current Tide
    103: (16, 4),  # Max Prob of Thunderstorms (24h)
    107: (20, 4),  # Peak Prob Time
}
TILE_Y = 4
TILE_H = 3

# Ids for the two panels this stage adds.  200 is RESERVED for the Tropical
# Cyclone panel (update_tc_dashboard_panel.py::TC_PANEL_ID), so never use it.
TITLE_PANEL_ID = 150
ARROW_PANEL_ID = 151

def drop_overrides(panel, names):
    """Remove byName field overrides for the given field names."""
    ov = panel.get("fieldConfig", {}).get("overrides", [])
    panel["fieldConfig"]["overrides"] = [
        o
        for o in ov
        if not (
            o.get("matcher", {}).get("id") == "byName"
            and o["matcher"].get("options") in names
        )
    ]


def build_text_panel():
    return {
        "datasource": {"type": "postgres", "uid": "supabase-postgres"},
        "fieldConfig": {"defaults": {}, "overrides": []},
        "gridPos": {"h": 4, "w": 24, "x": 0, "y": 0},
        "id": TITLE_PANEL_ID,
        "options": {
            "code": {"language": "html", "showLineNumbers": False, "showMiniMap": False},
            "content": TITLE_HTML,
            "mode": "html",
        },
        "title": "",
        "type": "text",
    }


def apply_wind_tide_layout(d: dict) -> list[dict]:
    """Apply the Manson layout stage to a built dashboard dict, in place.

    Dashboard-level metadata (uid, title, description, tags, refresh) is owned
    by build_manson_dashboard.py -- only the time window is set here, because
    the 7-day window is part of the layout.
    """
    d["time"] = {"from": "now", "to": "now+7d"}

    # ------------------------------------------------------------ variables
    for var in d.get("templating", {}).get("list", []):
        if var.get("name") == "location":
            var["current"] = {"text": "Manson Vermilion", "value": "Manson Vermilion"}
    d["templating"]["list"].append(
        {
            "current": {},
            "datasource": {"type": "postgres", "uid": "supabase-postgres"},
            "definition": COORDS_SQL,
            "hide": 2,
            "includeAll": False,
            "multi": False,
            "name": "location_coords",
            "options": [],
            "query": COORDS_SQL,
            "refresh": 2,
            "regex": "",
            "sort": 0,
            "type": "query",
            "label": "Location Coordinates",
        }
    )

    # ------------------------------------------------------- panel surgery
    by_id = {p.get("id"): p for p in d["panels"]}

    # Remove: Wind/Sea State/Tide row dividers + redundant Tide by Location.
    remove_ids = {900, 901, 902, 11}

    # -- 1. Wind Forecast: full width, drop the visible direction line -------
    wind = by_id[1]
    drop_overrides(wind, {"winddirmean", "winddirmean_sm1", "winddirmean_sp1"})
    wind["description"] = (
        "Wind speed forecast (kt) with upper/lower bounds. Predicted wind "
        "direction is shown as arrows in the strip directly below the chart."
    )
    wind["targets"][0]["rawSql"] = WIND_SQL
    wind["gridPos"] = {"h": 11, "w": 24, "x": 0, "y": 7}

    # -- 2. Collapse the stat panels into one slim row -----------------------
    for pid, (x, w) in TILE_ROW.items():
        by_id[pid]["gridPos"] = {"h": TILE_H, "w": w, "x": x, "y": TILE_Y}

    # -- 3. Re-flow the remaining charts / table -----------------------------
    by_id[104]["gridPos"] = {"h": 11, "w": 24, "x": 0, "y": 21}   # Sea State 24h
    by_id[10]["gridPos"] = {"h": 11, "w": 24, "x": 0, "y": 32}    # Tide Forecast
    by_id[12]["gridPos"] = {"h": 9, "w": 24, "x": 0, "y": 43}     # Tide Forecast Data

    # -- 4. New panels -------------------------------------------------------
    text_panel = build_text_panel()
    arrow_panel = build_echarts_arrow_panel(y=18)

    order = [
        text_panel,          # 150 title
        by_id[100], by_id[2], by_id[102], by_id[101], by_id[13], by_id[103], by_id[107],
        by_id[1],            # Wind Forecast
        arrow_panel,         # 151 arrows
        by_id[104],          # Sea State
        by_id[10],           # Tide Forecast
        by_id[12],           # Tide Forecast Data
    ]

    # Defensive: fail loudly if a panel was neither placed nor removed.
    placed = {p["id"] for p in order}
    leftover = [
        p for p in d["panels"]
        if p.get("id") not in placed and p.get("id") not in remove_ids
    ]
    if leftover:
        raise SystemExit(f"Unhandled panels would be dropped: {[p.get('id') for p in leftover]}")

    d["panels"] = order
    return order
