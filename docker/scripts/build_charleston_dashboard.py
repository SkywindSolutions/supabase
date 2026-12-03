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
  * 3 locations, all America/New_York with coordinates (customer-facing
    labels are "Name | Physical location | Latitude/Longitude", see
    DEFAULT_LOCATION below).  The bare names are what forecast_locations held
    before migration 20261110000003:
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
    plus the live three-part forecast-point label ("Name | Physical location |
    Latitude/Longitude"), because the group has three forecast points and a
    single hardcoded long location name (the Manson pattern) would be wrong for
    two of them.
  * LOCATION LABELS (customer request 2026-11-10): every forecast point is
    named "Name | Physical location | Latitude/Longitude" wherever it is
    displayed -- the location dropdown, the header, each single-location panel
    title and each row of the "... by Location" tables.  The Charleston feed
    publishes exactly those strings, so they are the stored locname and the
    dashboard simply displays locname; migration
    20261110000003_charleston_location_labels aligned forecast_locations with
    the fact table so the dropdown and the `locname = '$location'` filters
    agree.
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
SEA_STATE_WINDOW = "+24h"
TIDE_WINDOW = "+7d"

# Section divider titles.  Each mirrors the forecast window its charts pin to.
VISIBILITY_ROW_TITLE = "Visibility Forecast (Next 24 Hours)"
SEA_STATE_ROW_TITLE = "Sea State Forecast (Next 24 Hours)"
TIDE_ROW_TITLE = "Tide Forecast (Next 7 Days)"

# Sea state (significant wave height / primary wave period / primary wave
# direction) is a separate product with its own model.
SEA_STATE_MODEL = "gfs_wave"

# Customer-facing forecast-point label: "Name | Physical location |
# Latitude/Longitude" (e.g. "Cooper River | North Charleston Terminal |
# 32° 53.9268′ N, 79° 57.6199′ W").  The Charleston feed publishes these
# strings and they are stored as forecast_locations.locname (migration
# 20261110000003_charleston_location_labels), so every place that used to show
# a bare location name shows this string without any extra formatting.
DEFAULT_LOCATION = (
    "Charleston Harbor | Ravenel Bridge | 32\u00b0 48.0318\u2032 N, "
    "79\u00b0 54.9948\u2032 W"
)
LOCATION_LABEL_SUFFIX = " \u2014 ${location:raw}"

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
ID_CURRENT_WAVE_HEIGHT = 30
ID_CURRENT_WAVE_PERIOD = 31
ID_CURRENT_WAVE_DIRECTION = 32
ID_ROW_TIDE = 900
ID_TIDE_FORECAST = 10
ID_TIDE_BY_LOCATION = 11
ID_TIDE_DATA = 12
ID_ROW_VISIBILITY = 901
ID_ROW_SEA_STATE = 902
ID_SEA_STATE_FORECAST = 104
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
#
# PERFORMANCE (2026-11-02): the original resolved the run with
#   SELECT startdt FROM forecast_data WHERE group_id=... AND model=...
#     AND tidemean IS NOT NULL ORDER BY startdt DESC LIMIT 1
# which cannot use idx_forecast_data_tide_run_lookup for the ORDER BY (startdt is
# only the 4th key column, so the group/model prefix spans 3 locnames) and
# therefore scanned all ~587k tide rows in the group -- 8.5 s of pure run lookup.
# It now takes a per-location MAX(startdt) (each a one-row backward index probe)
# and picks the earliest of those maxima, i.e. the newest run that exists for
# EVERY forecast point -- the same run the old query was aiming at, since all
# three locations are ingested together.
#
# The panel only needs the two samples that BRACKET now, per location, so the
# run's ~1,008 rows are no longer pulled through v_forecast_data_display (whose
# ~2 ms/row unit+datum conversion was the remaining cost).  Instead a LATERAL
# probe on the raw table finds the before/after row id for each location (6 ids
# total) and the display view is joined back on the primary key, so conversion
# runs 6 times rather than 1,008.  5.8 s -> 21 ms warm.
# ---------------------------------------------------------------------------
TIDE_BY_LOCATION_SQL = f"""WITH latest_run AS (
  SELECT MIN(startdt) AS startdt
  FROM (
    SELECT l.locname,
           (SELECT MAX(f.startdt)
            FROM public.forecast_data f
            WHERE f.group_id = '{GID}'
              AND f.model = '$tide_model'
              AND f.locname = l.locname
              AND f.tidemean IS NOT NULL
              AND f.startdt <= NOW()::TIMESTAMPTZ) AS startdt
    FROM public.forecast_locations l
    WHERE l.group_id = '{GID}'
  ) per_location
),
before_ids AS (
  SELECT l.locname, p.id
  FROM public.forecast_locations l
  CROSS JOIN LATERAL (
    SELECT f.id
    FROM public.forecast_data f
    JOIN latest_run r ON f.startdt = r.startdt
    WHERE f.group_id = '{GID}'
      AND f.model = '$tide_model'
      AND f.locname = l.locname
      AND f.tidemean IS NOT NULL
      AND f.timestamp <= NOW()::TIMESTAMPTZ
    ORDER BY f.timestamp DESC
    LIMIT 1
  ) p
  WHERE l.group_id = '{GID}'
),
after_ids AS (
  SELECT l.locname, p.id
  FROM public.forecast_locations l
  CROSS JOIN LATERAL (
    SELECT f.id
    FROM public.forecast_data f
    JOIN latest_run r ON f.startdt = r.startdt
    WHERE f.group_id = '{GID}'
      AND f.model = '$tide_model'
      AND f.locname = l.locname
      AND f.tidemean IS NOT NULL
      AND f.timestamp > NOW()::TIMESTAMPTZ
    ORDER BY f.timestamp ASC
    LIMIT 1
  ) p
  WHERE l.group_id = '{GID}'
),
before_pt AS (
  SELECT v.locname, v.timestamp, v.tidemean_display, v.tide_datum
  FROM public.v_forecast_data_display v
  JOIN before_ids i ON i.id = v.id
),
after_pt AS (
  SELECT v.locname, v.timestamp, v.tidemean_display
  FROM public.v_forecast_data_display v
  JOIN after_ids i ON i.id = v.id
)
SELECT
  b.locname AS "Location",
  NOW()::TIMESTAMPTZ AS "Current Time",
  CASE
    WHEN a.timestamp IS NOT NULL
      THEN b.tidemean_display + (a.tidemean_display - b.tidemean_display)
        * EXTRACT(EPOCH FROM (NOW()::TIMESTAMPTZ - b.timestamp))
        / NULLIF(EXTRACT(EPOCH FROM (a.timestamp - b.timestamp)), 0)
    ELSE b.tidemean_display
  END AS "Predicted Value",
  b.tide_datum AS "Datum"
FROM before_pt b
LEFT JOIN after_pt a ON a.locname = b.locname
ORDER BY 1"""

# ---------------------------------------------------------------------------
# Sea State SQL (significant wave height / primary wave period / primary wave
# direction) from gfs_wave.
#
# Structure follows Manson's proven sea-state panel -- height on the left axis,
# period on the right, direction as axis-hidden tooltip-only series -- but the
# RUN SELECTION is hardened.  Manson's version takes MAX(startdt) and stops
# there; Charleston's gfs_wave keeps a freshly-ingested PARTIAL run in the table
# (e.g. 22 of 193 rows, ~21 h of valid time) right after each cycle, and picking
# it would render a chart that stops one hour short of the 24-hour window.  This
# selects the newest run that actually reaches $__timeTo(), falling back to the
# newest run when none does.
#
# htsgw_display is used so the m -> ft conversion comes from
# forecast_unit_preferences (migration 20261102000001_charleston_sea_state_wave_height_ft)
# rather than being hardcoded here.  perpw/dirpw are not lengths and pass
# through unchanged.
#
# PERFORMANCE (2026-11-02).  Two planner traps removed:
#   1. The candidate runs are now collected with a chain of MAX(startdt) probes
#      (r1/r2/r3) instead of `SELECT DISTINCT startdt ... ORDER BY startdt DESC
#      LIMIT 3`.  Each probe is a single backward index probe on
#      idx_forecast_data_tide_run_lookup; the DISTINCT form scanned all ~20.6k
#      gfs_wave rows for the location and sorted them (2.3 s).
#   2. The run candidate query must NOT filter `htsgw IS NOT NULL`.  That
#      predicate makes the planner prefer the much smaller partial index
#      idx_forecast_data_sea_state_lookup, which cannot supply startdt order, so
#      MAX(startdt) degenerated into a full 20.6k-row scan (2.5 s vs 3.7 ms with
#      the predicate dropped).  The coverage check below still requires htsgw, so
#      the selected run is guaranteed to carry wave data.
# The data fetch also joins the chosen run instead of using
# `startdt = (SELECT ...)`, which keeps the planner on the same index.
# ---------------------------------------------------------------------------
SEA_STATE_SQL = f"""WITH r1 AS (
  SELECT MAX(startdt) AS startdt
  FROM public.forecast_data
  WHERE group_id = '{GID}'
    AND model = '{SEA_STATE_MODEL}'
    AND locname = '$location'
    AND startdt <= $__timeFrom()
),
r2 AS (
  SELECT MAX(startdt) AS startdt
  FROM public.forecast_data
  WHERE group_id = '{GID}'
    AND model = '{SEA_STATE_MODEL}'
    AND locname = '$location'
    AND startdt <= $__timeFrom()
    AND startdt < (SELECT startdt FROM r1)
),
r3 AS (
  SELECT MAX(startdt) AS startdt
  FROM public.forecast_data
  WHERE group_id = '{GID}'
    AND model = '{SEA_STATE_MODEL}'
    AND locname = '$location'
    AND startdt <= $__timeFrom()
    AND startdt < (SELECT startdt FROM r2)
),
candidates AS (
  SELECT startdt FROM r1
  UNION ALL SELECT startdt FROM r2
  UNION ALL SELECT startdt FROM r3
),
covering AS (
  SELECT c.startdt
  FROM candidates c
  WHERE (
    SELECT MAX(f.forecastdtutc)
    FROM public.forecast_data f
    WHERE f.group_id = '{GID}'
      AND f.model = '{SEA_STATE_MODEL}'
      AND f.locname = '$location'
      AND f.startdt = c.startdt
      AND f.htsgw IS NOT NULL
  ) >= $__timeTo()
  ORDER BY c.startdt DESC
  LIMIT 1
),
selected_run AS (
  SELECT COALESCE(
    (SELECT startdt FROM covering),
    (SELECT startdt FROM r1)
  ) AS startdt
)
SELECT
  v.forecastdtutc AS "time",
  ROUND(v.htsgw_display::numeric, 2) AS "htsgw_ft",
  ROUND(v.perpw_display::numeric, 1) AS "perpw",
  MOD(MOD(v.dirpw_display::numeric, 360) + 360, 360) AS "dirpw_compass",
  MOD(MOD(v.dirpw_display::numeric, 360) + 360, 360) AS "dirpw_deg"
FROM public.v_forecast_data_display v
JOIN selected_run r ON v.startdt = r.startdt
WHERE
  v.locname = '$location'
  AND v.group_id = '{GID}'
  AND v.model = '{SEA_STATE_MODEL}'
  AND v.forecastdtutc >= $__timeFrom()
  AND v.forecastdtutc < $__timeTo()
  AND (v.htsgw IS NOT NULL OR v.perpw IS NOT NULL OR v.dirpw IS NOT NULL)
ORDER BY 1"""

# ---------------------------------------------------------------------------
# Tide panels copied from Manson (Current Tide, Tide Forecast, Tide Forecast
# Data) get their SQL replaced with these versions.
#
# PERFORMANCE (2026-11-02): the copied queries resolve the run with
#   SELECT DISTINCT startdt FROM forecast_data
#   WHERE startdt <= $__timeFrom() AND group_id=... AND model=... AND tidemean IS NOT NULL
#   ORDER BY startdt DESC LIMIT N
# For "Current Tide" that had NO locname predicate, so idx_forecast_data_tide_run_lookup
# (group_id, model, locname, startdt) could not be walked in startdt order -- the
# planner scanned all 587,353 index entries and hash-aggregated them to 586 runs
# (2.3 s), then ran two correlated coverage subqueries and finally re-scanned the
# chosen run.  Measured: 9.6 s.
#
# Every panel here shows ONE location, so scoping the run resolution to
# `locname = '$location'` lets the same index answer it as a short backward scan
# (LIMIT 24 over an index-ordered prefix).  The data fetch then JOINS the chosen
# run rather than filtering `startdt = (SELECT ...)`: with the scalar form the
# planner abandoned the run index for a bitmap-AND over unrelated indexes.
# Verified byte-identical output against the previous queries for all three
# locations at a frozen NOW().
# ---------------------------------------------------------------------------
_RUN_SELECT_LOCATION = f"""(
    SELECT s.startdt FROM (
      SELECT DISTINCT startdt
      FROM public.forecast_data
      WHERE startdt <= $__timeFrom()
        AND locname = '$location'
        AND group_id = '{GID}'
        AND model = '$tide_model'
        AND tidemean IS NOT NULL
      ORDER BY startdt DESC
      LIMIT 24
    ) s
    WHERE (
      SELECT MAX(f.forecastdtutc)
      FROM public.forecast_data f
      WHERE f.group_id = '{GID}'
        AND f.model = '$tide_model'
        AND f.locname = '$location'
        AND f.startdt = s.startdt
        AND f.tidemean IS NOT NULL
    ) >= $__timeTo()
    ORDER BY s.startdt DESC
    LIMIT 1
  )"""

CURRENT_TIDE_SQL = f"""WITH latest_run AS (
  SELECT s.startdt
  FROM (
    SELECT DISTINCT startdt
    FROM public.forecast_data
    WHERE startdt <= $__timeFrom()
      AND locname = '$location'
      AND group_id = '{GID}'
      AND model = '$tide_model'
      AND tidemean IS NOT NULL
    ORDER BY startdt DESC
    LIMIT 24
  ) s
  WHERE (
    SELECT MAX(f.forecastdtutc) FROM public.forecast_data f
    WHERE f.group_id = '{GID}'
      AND f.model = '$tide_model'
      AND f.locname = '$location'
      AND f.startdt = s.startdt
      AND f.tidemean IS NOT NULL
  ) >= $__timeTo()
  ORDER BY s.startdt DESC
  LIMIT 1
),
before_pt AS (
  SELECT v.timestamp, v.tidemean_display
  FROM public.v_forecast_data_display v
  JOIN latest_run r ON v.startdt = r.startdt
  WHERE v.tidemean_display IS NOT NULL
    AND v.locname = '$location'
    AND v.group_id = '{GID}'
    AND v.model = '$tide_model'
    AND v.timestamp <= NOW()::TIMESTAMPTZ
  ORDER BY v.timestamp DESC
  LIMIT 1
),
after_pt AS (
  SELECT v.timestamp, v.tidemean_display
  FROM public.v_forecast_data_display v
  JOIN latest_run r ON v.startdt = r.startdt
  WHERE v.tidemean_display IS NOT NULL
    AND v.locname = '$location'
    AND v.group_id = '{GID}'
    AND v.model = '$tide_model'
    AND v.timestamp > NOW()::TIMESTAMPTZ
  ORDER BY v.timestamp ASC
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

TIDE_FORECAST_SQL = f"""SELECT
  v.forecastdtutc AS "time",
  v.tidemean_display,
  v.tideub_display,
  v.tidelb_display
FROM public.v_forecast_data_display v
JOIN {_RUN_SELECT_LOCATION} r ON v.startdt = r.startdt
WHERE
  v.tidemean_display IS NOT NULL
  AND v.locname = '$location'
  AND v.group_id = '{GID}'
  AND v.model = '$tide_model'
  AND $__timeFilter(v.forecastdtutc)
ORDER BY 1"""

TIDE_DATA_SQL = f"""SELECT
  v.forecastdtutc AS "Date (${{__timezone}})",
  v.tidemean_display AS "Predicted Value",
  v.tideub_display AS "Tide Upper Bound",
  v.tidelb_display AS "Tide Lower Bound"
FROM public.v_forecast_data_display v
JOIN {_RUN_SELECT_LOCATION} r ON v.startdt = r.startdt
WHERE
  v.tidemean_display IS NOT NULL
  AND v.locname = '$location'
  AND v.group_id = '{GID}'
  AND v.model = '$tide_model'
  AND $__timeFilter(v.forecastdtutc)
ORDER BY 1"""

# ---------------------------------------------------------------------------
# "Visibility by Location": latest visibility per forecast point.
#
# PERFORMANCE (2026-11-02): the Mobile Bay original used
#   SELECT DISTINCT ON (locname) ... ORDER BY locname, timestamp DESC
# which forced a scan of all ~67.5k fog_1 rows for the group (1.3 s).  A
# per-location LATERAL `ORDER BY timestamp DESC LIMIT 1` is a single backward
# index probe per point on idx_forecast_data_group_model_locname_ts, and the
# location list comes from forecast_locations (3 rows).
# ---------------------------------------------------------------------------
VISIBILITY_BY_LOCATION_SQL = f"""SELECT
  l.locname AS "Location",
  f.timestamp AS "Last Updated",
  f.vismean AS "Predicted Visibility"
FROM public.forecast_locations l
CROSS JOIN LATERAL (
  SELECT x.timestamp, x.vismean
  FROM public.forecast_data x
  WHERE x.group_id = '{GID}'
    AND x.model = '$visibility_model'
    AND x.locname = l.locname
    AND x.vismean IS NOT NULL
    AND x.timestamp <= NOW()::TIMESTAMPTZ
  ORDER BY x.timestamp DESC
  LIMIT 1
) f
WHERE l.group_id = '{GID}'
ORDER BY l.locname"""

# ---------------------------------------------------------------------------
# Header text panel: group-level title + the live three-part forecast-point
# label ("Name | Physical location | Latitude/Longitude").  The coordinates are
# already part of locname, so no separate coordinates variable is needed.
# ---------------------------------------------------------------------------
TITLE_HTML = (
    '<div style="padding:2px 6px;">'
    '<div style="font-size:30px;font-weight:700;line-height:1.25;'
    'color:#3274D9;">Charleston, South Carolina</div>'
    '<div style="font-size:15px;margin-top:4px;color:rgba(128,128,128,0.95);">'
    "${location:raw}"
    "</div></div>"
)

# ---------------------------------------------------------------------------
# Template-variable queries.
#
# These run on every dashboard load and on every time-range change, so they must
# not scan the fact table.  grp_charleston holds >1.2M forecast_data rows and
# every run rewrites a multi-day horizon, so even a "last 2 days" predicate on
# `timestamp` matches hundreds of thousands of rows (all overlapping runs).  The
# original variable queries -- inherited from the Manson/Mobile Bay templates --
# took 17-29 s EACH once the group grew, which stalled the dashboard and made
# Grafana's image renderer time out.
#
# Fixes:
#   * `location` reads public.forecast_locations (a handful of rows) instead of
#     DISTINCT locname over the fact table.  Its values are already the
#     three-part labels the feed publishes (see DEFAULT_LOCATION above).
#   * `datum` asks the vertical-datum helpers first (they only read
#     forecast_locations.metadata) and only falls back to a single recent
#     forecast_data row, instead of DISTINCT tide_datum over the display view.
#   * `tide_model` / `visibility_model` are HIDDEN and pinned to one model, so
#     they are `custom` variables with no query at all.  They previously ran
#     DISTINCT model over the fact table for a value that never changed.
#     scripts/default_models.json is the source of truth for those model names.
# ---------------------------------------------------------------------------
LOCATION_SQL = (
    "SELECT locname FROM public.forecast_locations l "
    f"WHERE l.group_id = '{GID}' AND l.locname IS NOT NULL "
    "ORDER BY 1"
)
LOCATION_TZ_SQL = (
    "SELECT COALESCE("
    f"(SELECT timezone FROM public.forecast_locations WHERE group_id = '{GID}' "
    "AND locname = '$location' LIMIT 1), "
    f"(SELECT default_timezone FROM public.customer_groups WHERE group_id = '{GID}'), "
    "'UTC')"
)
# The y-axis datum label must match the values, which come from the display view.
# The view resolves COALESCE(display_vertical_datum, storage_vertical_datum,
# forecast_data.datum); fn_vertical_datum_name() covers the first two terms from
# forecast_locations.metadata, and the final fallback reads one recent row.
DATUM_SQL = f"""SELECT COALESCE(
  (SELECT public.fn_vertical_datum_name('{GID}', l.locid)
   FROM public.forecast_locations l
   WHERE l.group_id = '{GID}' AND l.locname = '$location'
   LIMIT 1),
  (SELECT f.datum
   FROM public.forecast_data f
   WHERE f.group_id = '{GID}'
     AND f.locname = '$location'
     AND f.tidemean IS NOT NULL
     AND f.datum IS NOT NULL
     AND f.timestamp >= NOW() - INTERVAL '2 days'
   ORDER BY f.timestamp DESC
   LIMIT 1)
)"""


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


# Latest sea-state sample at-or-before now for the selected location.  Read
# from the display view so htsgw_display carries the configured ft conversion.
WAVE_TILE_SQL = f"""SELECT
  {{select_expr}} AS "{{alias}}"
FROM public.v_forecast_data_display
WHERE
  {{not_null}} IS NOT NULL
  AND locname = '$location'
  AND group_id = '{GID}'
  AND model = '{SEA_STATE_MODEL}'
  AND timestamp <= NOW()::TIMESTAMPTZ
ORDER BY timestamp DESC, startdt DESC NULLS LAST
LIMIT 1"""


def build_wave_tile(
    panel_id: int,
    title: str,
    description: str,
    select_expr: str,
    alias: str,
    not_null: str,
    unit: str,
    steps: list[dict],
    decimals: int | None = None,
) -> dict:
    """Build a "current value" stat tile for one sea-state field.

    Mirrors the styling of the copied tide/visibility tiles: 3-row height,
    coloured threshold background, centred value at STAT_VALUE_SIZE.
    """
    defaults = {
        "color": {"mode": "thresholds"},
        "mappings": [],
        "thresholds": {"mode": "absolute", "steps": steps},
        "unit": unit,
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "datasource": {"type": "postgres", "uid": "supabase-postgres"},
        "description": description,
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "gridPos": {"h": 3, "w": 4, "x": 0, "y": 4},
        "id": panel_id,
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
            "text": {"valueSize": STAT_VALUE_SIZE},
        },
        "targets": [
            {
                "datasource": {"type": "postgres", "uid": "supabase-postgres"},
                "editorMode": "code",
                "format": "table",
                "rawQuery": True,
                "rawSql": WAVE_TILE_SQL.format(
                    select_expr=select_expr, alias=alias, not_null=not_null
                ),
                "refId": "A",
            }
        ],
        "title": title,
        "type": "stat",
    }



def build_templating() -> dict:
    """Template variables shared by the tide, visibility and sea-state panels.

    See the notes above LOCATION_SQL for why the model variables are `custom`
    (no query) and the location/datum variables avoid the fact table.
    """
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

    def custom_var(name, label, value):
        """Hidden, fixed-value variable -- costs no database round-trip."""
        return {
            "current": {"text": value, "value": value},
            "hide": 2,
            "includeAll": False,
            "multi": False,
            "name": name,
            "options": [{"text": value, "value": value, "selected": True}],
            "query": value,
            "type": "custom",
            "label": label,
        }

    return {
        "list": [
            custom_var("tide_model", "Tide Model", TIDE_MODEL),
            custom_var("visibility_model", "Visibility Model", VISIBILITY_MODEL),
            # Visible dropdown so the customer can switch forecast point.  Each
            # option IS the "Name | Physical location | Latitude/Longitude"
            # label (it is the stored locname).
            query_var("location", "Location", LOCATION_SQL, DEFAULT_LOCATION, hide=0),
            query_var(
                "location_tz",
                "Location Timezone",
                LOCATION_TZ_SQL,
                "America/New_York",
            ),
            query_var("datum", "Datum", DATUM_SQL, "MLLW", refresh=1),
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

    # ---------------------------------------------------- sea-state panels
    # The chart is Manson's proven sea-state panel (height left, period right,
    # direction tooltip-only); only its query is replaced below.
    sea_state = panel_by_id(manson, ID_SEA_STATE_FORECAST)
    current_wave_height = build_wave_tile(
        ID_CURRENT_WAVE_HEIGHT,
        "Current Wave Height",
        "Most recent significant wave height at-or-before now for the selected "
        "location.",
        "htsgw_display",
        "htsgw_display",
        "htsgw",
        "lengthft",
        [
            {"color": "green", "value": None},
            {"color": "yellow", "value": 3},
            {"color": "red", "value": 6},
        ],
        decimals=1,
    )
    current_wave_period = build_wave_tile(
        ID_CURRENT_WAVE_PERIOD,
        "Current Wave Period",
        "Most recent primary wave period at-or-before now for the selected "
        "location.",
        "perpw_display",
        "perpw",
        "perpw",
        "s",
        [{"color": "green", "value": None}],
        decimals=1,
    )
    current_wave_direction = build_wave_tile(
        ID_CURRENT_WAVE_DIRECTION,
        "Current Wave Direction",
        "Most recent primary wave direction at-or-before now for the selected "
        "location.",
        "MOD(MOD(dirpw_display::numeric, 360) + 360, 360)",
        "dirpw",
        "dirpw",
        "degree",
        [{"color": "green", "value": None}],
        decimals=0,
    )
    sea_state_tiles = [
        current_wave_height,
        current_wave_period,
        current_wave_direction,
    ]

    tide_panels = [current_time, current_tide, tide_forecast, tide_data]
    visibility_panels = [current_vis, vis_forecast, vis_probability, vis_by_location]

    # ------------------------------------------------------- string rewrites
    # group_id first (source dashboards hardcode their own group), then the
    # model placeholder each half of the dashboard uses.
    for panel in [
        title_panel,
        *tide_panels,
        *visibility_panels,
        *sea_state_tiles,
        sea_state,
        tide_by_location,
    ]:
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
    sea_state["id"] = ID_SEA_STATE_FORECAST

    # --------------------------------------------- location in panel titles
    # Customer request (2026-11-10): every panel that describes ONE forecast
    # point names it with the same three-part label the dropdown shows.  The
    # label is the stored locname, so `${location:raw}` is all that is needed.
    # The "... by Location" tables are excluded on purpose: they list every
    # forecast point and label each row instead.
    for panel in (
        vis_forecast,
        vis_probability,
        sea_state,
        tide_forecast,
        tide_data,
    ):
        panel["title"] = f"{panel['title']}{LOCATION_LABEL_SUFFIX}"

    # Sea State: replace Manson's MAX(startdt) selection with the hardened one
    # (see SEA_STATE_SQL) so a freshly-ingested partial run cannot leave the
    # 24-hour chart one hour short.
    sea_state["targets"][0]["rawSql"] = SEA_STATE_SQL
    sea_state["description"] = (
        "GFS Wave sea-state forecast over the next 24 hours: significant wave "
        "height (ft, left axis), primary wave period (s, right axis), and "
        "primary wave direction (compass + degrees in the tooltip) at each "
        "forecast hour."
    )

    # Tide by Location: replace the template SQL with the run-pinned, display
    # view version validated against grp_charleston.
    tide_by_location["targets"][0]["rawSql"] = TIDE_BY_LOCATION_SQL
    tide_by_location["description"] = (
        "Current tide height at each Charleston forecast point, interpolated "
        "between the bracketing samples of the latest model run. Heights are "
        "relative to the display datum shown in the Datum column."
    )

    # Tide / visibility panels copied from Manson and Mobile Bay: swap in the
    # index-friendly, single-location versions (see the constants above).
    # Current Tide was the worst panel on the dashboard at 9.6 s.
    current_tide["targets"][0]["rawSql"] = CURRENT_TIDE_SQL
    tide_forecast["targets"][0]["rawSql"] = TIDE_FORECAST_SQL
    tide_data["targets"][0]["rawSql"] = TIDE_DATA_SQL
    vis_by_location["targets"][0]["rawSql"] = VISIBILITY_BY_LOCATION_SQL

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
    pin_time_window(sea_state, SEA_STATE_WINDOW)
    pin_time_window(tide_forecast, TIDE_WINDOW)

    # "Tide Forecast Data" lives in the same next-7-days window as the chart
    # above it; TIDE_DATA_SQL already carries the $__timeFilter bound, and
    # pinning the panel window keeps the table and chart showing the same seven
    # days wherever the dashboard time picker is set.
    pin_time_window(tide_data, TIDE_WINDOW)

    # ------------------------------------------------------- tile typography
    # One fixed value size for the data tiles so the row reads uniformly.
    set_stat_text_size(current_tide)
    set_stat_text_size(current_vis)
    for tile in sea_state_tiles:
        set_stat_text_size(tile)

    # Six tiles share one 24-column row, so each gets w=4 -- and at that width
    # the panel header only fits ~20 characters, which truncated "Current
    # Visibility" and "Current Wave Direction" to "Current ...".  Short labels
    # keep every box readable; the unit on the value and the panel description
    # carry the rest of the meaning.  (Same concise naming as Manson's tiles:
    # "Wind Speed", "Gusts", "Direction".)
    for panel, title in (
        (current_time, "Time"),
        (current_tide, "Tide"),
        (current_vis, "Visibility"),
        (current_wave_height, "Wave Height"),
        (current_wave_period, "Wave Period"),
        (current_wave_direction, "Wave Direction"),
    ):
        panel["title"] = title

    # ------------------------------------------------------------- grid layout
    # Visibility and Sea State (both 24-hour products) lead; the 7-day Tide
    # section closes the dashboard -- the same order Manson uses (wind, sea
    # state, tide).
    # 24-column grid:
    #   y=0   header title (h=4)
    #   y=4   slim tile row (h=3), six tiles at w=4:
    #         Current Time | Current Tide | Current Visibility |
    #         Current Wave Height | Current Wave Period | Current Wave Direction
    #   y=7   "Visibility Forecast (Next 24 Hours)" row header
    #   y=8   Visibility Forecast chart, +24h (h=9)
    #   y=17  Probability of Reduced Visibility, +24h (h=9)
    #   y=26  Visibility by Location table (h=7)
    #   y=33  "Sea State Forecast (Next 24 Hours)" row header
    #   y=34  Sea State Forecast chart, +24h (h=11)
    #   y=45  "Tide Forecast (Next 7 Days)" row header
    #   y=46  Tide Forecast chart, +7d (h=11)
    #   y=57  Tide by Location table (h=8)
    #   y=65  Tide Forecast Data table, +7d (h=9)
    title_panel["gridPos"] = {"h": 4, "w": 24, "x": 0, "y": 0}
    for panel, x in (
        (current_time, 0),
        (current_tide, 4),
        (current_vis, 8),
        (current_wave_height, 12),
        (current_wave_period, 16),
        (current_wave_direction, 20),
    ):
        panel["gridPos"] = {"h": 3, "w": 4, "x": x, "y": 4}
    vis_forecast["gridPos"] = {"h": 9, "w": 24, "x": 0, "y": 8}
    vis_probability["gridPos"] = {"h": 9, "w": 24, "x": 0, "y": 17}
    vis_by_location["gridPos"] = {"h": 7, "w": 24, "x": 0, "y": 26}
    sea_state["gridPos"] = {"h": 11, "w": 24, "x": 0, "y": 34}
    tide_forecast["gridPos"] = {"h": 11, "w": 24, "x": 0, "y": 46}
    tide_by_location["gridPos"] = {"h": 8, "w": 24, "x": 0, "y": 57}
    tide_data["gridPos"] = {"h": 9, "w": 24, "x": 0, "y": 65}

    panels = [
        title_panel,
        # slim tile row (six tiles)
        current_time,
        current_tide,
        current_vis,
        current_wave_height,
        current_wave_period,
        current_wave_direction,
        # visibility (next 24 hours) -- above the tide section per customer request
        build_row_panel(ID_ROW_VISIBILITY, VISIBILITY_ROW_TITLE, y=7),
        vis_forecast,
        vis_probability,
        vis_by_location,
        # sea state (next 24 hours) -- second 24-hour product, before tide
        build_row_panel(ID_ROW_SEA_STATE, SEA_STATE_ROW_TITLE, y=33),
        sea_state,
        # tide (next 7 days)
        build_row_panel(ID_ROW_TIDE, TIDE_ROW_TITLE, y=45),
        tide_forecast,
        tide_by_location,
        tide_data,
    ]

    # ----------------------------------------------------- dashboard assembly
    dashboard = {
        "annotations": copy.deepcopy(manson["annotations"]),
        "description": (
            "Tide, visibility and sea-state forecast data for Charleston "
            "Forecasts at Cooper River | North Charleston Terminal | 32\u00b0 "
            "53.9268\u2032 N, 79\u00b0 57.6199\u2032 W; Charleston Harbor | Ravenel "
            "Bridge | 32\u00b0 48.0318\u2032 N, 79\u00b0 54.9948\u2032 W; Charleston "
            "Harbor Offshore | Racon Buoy | 32\u00b0 35.3848\u2032 N, 79\u00b0 "
            "32.4917\u2032 W. Tide heights are relative to MLLW; wave height is "
            "shown in feet. Customer-facing dashboard; no observation data."
        ),
        "editable": False,
        "fiscalYearStartMonth": 0,
        "graphTooltip": 1,
        "id": None,
        "links": [],
        "panels": panels,
        "refresh": "5m",
        "schemaVersion": 39,
        "tags": ["customer", "charleston", "tide", "visibility", "sea state", "combined"],
        "templating": build_templating(),
        "time": {"from": "now", "to": "now+7d"},
        "timepicker": {},
        "timezone": "utc",
        "title": f"{DISPLAY_NAME} \u2014 Tide, Visibility & Sea State Forecast",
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
