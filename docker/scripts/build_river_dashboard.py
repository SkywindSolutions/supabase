#!/usr/bin/env python3
"""
Build groups/grp_river/river_flow.json — the daily river-flow forecast
dashboard for the four western-US gauges.

WHAT THIS PRODUCT IS
--------------------
One row per gauge, per forecast date, per lead day (0 … 14) in
public.river_forecast.  A single run produces the whole 15-day sequence; every
ensemble member is one internally consistent 15-day trajectory, so consecutive
rows of one forecast_date are ONE forecast, never 15 independent ones.  The
dashboard therefore plots exactly one run at a time — the newest forecast_date
*for the selected gauge* (not the newest row in the table: a gauge can be
missing from a run).

Units are cfs (a volumetric flow).  lead_day is in DAYS, not hours.  The model
days are local standard days in America/Denver, so `valid_date` is converted to
local noon before it is handed to Grafana as a time axis — the axis labels are
then the local dates the model meant, not UTC-shifted ones.

CONVENTIONS REUSED (deliberately, so this looks like every other panel)
----------------------------------------------------------------------
* Provisioning path, folder-per-group, dashboards.yaml provider, `editable:
  false`, schemaVersion 39 — identical to every other customer dashboard.
* Access path: the Grafana `postgres` datasource (uid `supabase-postgres`,
  role `grafana_ro`, BYPASSRLS).  Every existing panel reads the database this
  way.  See the note in DOCS/AUTH below for why PostgREST is not the transport
  used by a Grafana panel.
* 90 % band: the same `custom.fillBelowTo` + `fillOpacity` grammar used by the
  tide panels (`customer/tide.json`, `grp_boynton/tide.json`).  The band is
  drawn from p95_cfs down to p05_cfs and is NOT reordered or clamped, so an
  asymmetric ensemble (mean outside the band) renders as the model produced it.
* Location selection: a query variable whose VALUE is the key every panel
  filters on, with `${gauge:text}` used in titles — the Charleston /
  Port Everglades pattern.
* Mixed-unit panel: the second y-axis (`custom.axisPlacement: right`) comes
  from the sea-state panel (`grp_portEverGlades`, id 104).
* Header line carrying the run's provenance (`${model_inputs}`): run date,
  `generated_utc` in local time, anchor day, newest observed-weather day, snow
  map age and ensemble size — the same "Last Updated" style every other
  customer dashboard puts under its title.

WHAT HAD TO BE ADDED (there was no existing precedent)
------------------------------------------------------
* `time` derived from a DATE (`river_forecast.valid_date`), because every other
  product stores a timestamptz.  The expression is
  `(valid_date::timestamp + interval '12 hours') AT TIME ZONE 'America/Denver'`
  — local noon, which is unambiguous in both MST and MDT.
* Per-gauge run selection `forecast_date = max(forecast_date) for this gauge`,
  instead of `startdt <= $__timeFrom()` (there is no startdt column here).
* A per-gauge staleness marker (§5 of the brief), rendered inside the header
  sentence rather than as its own panel.
* A "today (local)" dashboard annotation, since the plot is day-resolution and
  needs an explicit marker for day 0.

NO STAT-TILE ROW (2026-12-02)
-----------------------------
An earlier revision opened with six stat tiles (Local Time / Run Date /
Generated / Status / Anchor / Snow Age).  Five of them restated the header
sentence in a much larger font, and the clock read "3 am" for anyone not in
Mountain time.  The row is gone; the one value that carried unique information
— whether this gauge is behind the newest run — is now part of the header
sentence and is coloured orange when it fires.  The dashboard opens on the
forecast chart itself.

WHAT IS DELIBERATELY NOT DONE
-----------------------------
* **No observations on the customer dashboard.** Every other customer product
  (wind, tide, visibility, sea state, hail) is a forecast-only view, and this
  one is too: no `observed_cfs` series, no observed/quality columns, no
  forecast-vs-observed chart. `observed_cfs` is NULL on every live row anyway,
  so there was nothing honest to draw; it is neither substituted with
  `mean_cfs` nor repointed at another table. The forecast-vs-observed material
  lives in the INTERNAL dashboard written by the same script
  (`internal/river_flow_verification.json`), which is where the estate keeps
  `tide_verification`, `wind_verification` and `visibility_verification`.
* The two probabilities are plotted with their own climatological reference
  (clim_p10_cfs / clim_p90_cfs) on a second axis, because a probability without
  its reference flow is uninterpretable.  They are never labelled as flood risk.
* No NWS official forecast, no flood-stage / action / minor / moderate / major
  lines, no "vs. official forecast" element: that comparison does not exist.

TWO OUTPUTS, ONE BUILDER
------------------------
    groups/grp_river/river_flow.json      customer, forecast only
    internal/river_flow_verification.json internal, forecast vs observed

They are built together so the SQL, the band grammar and the wording cannot

drift apart. The internal file needs no provider change (the existing
`Internal Dashboards` provider polls `provisioning/dashboards/internal/`).
"""

import json
from pathlib import Path

DASHBOARDS = (
    Path(__file__).resolve().parents[1]
    / "volumes" / "grafana" / "provisioning" / "dashboards"
)
OUT = DASHBOARDS / "groups" / "grp_river" / "river_flow.json"

# Internal companion: the ONLY place in this product that draws observations.
OUT_INTERNAL = DASHBOARDS / "internal" / "river_flow_verification.json"
UID_INTERNAL = "internal-river-flow-verification"
TITLE_INTERNAL = "River Flow Forecast Verification (Internal)"

GID = "grp_river"
UID = "river_flow-grp_river"
TITLE = "River Flow Forecasts — Daily Flow, 15-Day Outlook"
LOCAL_TZ = "America/Denver"

# The four gauges.  Ordered largest → smallest mean flow.  `short` is used for
# the overview panel titles (the USGS locname is too long for a 6-wide panel).
GAUGES = [
    ("USGS-13235000", "sf_payette_lowman",
     "South Fork Payette at Lowman, ID",
     "SOUTH FORK PAYETTE RIVER AT LOWMAN, ID"),
    ("USGS-13185000", "boise_twin_springs",
     "Boise River nr Twin Springs, ID",
     "BOISE RIVER NR TWIN SPRINGS ID"),
    ("USGS-13010065", "snake_flagg_ranch",
     "Snake River at Flagg Ranch, WY",
     "SNAKE RIVER AB JACKSON LAKE AT FLAGG RANCH WY"),
    ("USGS-09196500", "pine_creek_fremont",
     "Pine Creek above Fremont Lake, WY",
     "PINE CREEK ABOVE FREMONT LAKE, WY"),
]
DEFAULT_GAUGE = GAUGES[0][0]
DEFAULT_GAUGE_TEXT = GAUGES[0][3]

MODEL = "diff_v4_gsrt"
FLOW_UNIT = "suffix: cfs"

# Dashboard window.
#
# A run covers lead days 0..14 — exactly 15 days — so the axis must span 15 days
# and no more.  The window was `now-1d` .. `now+16d`, which drew TWO dead days to
# the right of the last forecast day (plus one to the left when the run was
# made today), which is what the sales review spotted as "the last date on the
# graph has no data".
#
# Why not an exact fit: the newest run is yesterday's until the 16:15 UTC job
# lands and today's afterwards, so the true span is `now-1d..now+13d` for part
# of the day and `now..now+14d` for the rest.  A static relative range cannot
# follow that, so the window is the union of both — 15 days, starting one day
# early.  That never hides a forecast day, and leaves at most ONE spare day
# (on the left once today's run has landed, on the right before it has).
# The alternative — an absolute range rewritten per run — would fit exactly but
# would break for anyone who leaves the page open across the job.
TIME_FROM = "now-1d"
TIME_TO = "now+14d"

# Panel ids.  id 200 is reserved for the Tropical Cyclone injector
# (update_tc_dashboard_panel.py) across the estate — do not use it.
ID_TITLE = 150
ID_BANNER_FORECAST = 901
ID_MAIN_CHART = 1
ID_CAVEAT = 2
ID_METHODOLOGY = 3
ID_PROB_HIGH = 10
ID_PROB_LOW = 11
ID_DATA_TABLE = 12
ID_BANNER_GAUGES = 902
ID_OVERVIEW_BASE = 20  # 20..23, one per gauge
ID_ROW_VERIFY = 903
ID_VERIFY_NOTE = 30
ID_VERIFY_CHART = 31
ID_VERIFY_TABLE = 32

PG_DS = {"type": "postgres", "uid": "supabase-postgres"}

# ---------------------------------------------------------------------------
# Shared SQL fragments
# ---------------------------------------------------------------------------

# Local-day → Grafana time axis.  Noon local is DST-safe and keeps the tick
# label on the date the model actually forecast.
TIME_EXPR = (
    "(r.valid_date::timestamp + INTERVAL '12 hours') "
    f"AT TIME ZONE '{LOCAL_TZ}'"
)

# Newest run *for this gauge* — not max(forecast_date) of the whole table.
LATEST_RUN_FOR_GAUGE = f"""(
    SELECT MAX(forecast_date)
    FROM public.river_forecast
    WHERE group_id = '{GID}' AND source = 'live' AND gauge = '$gauge'
  )"""

# Newest run anywhere in the group, used only to decide "stale".
LATEST_RUN_IN_GROUP = f"""(
    SELECT MAX(forecast_date)
    FROM public.river_forecast
    WHERE group_id = '{GID}' AND source = 'live'
  )"""


def series_sql(gauge_expr: str, with_observed: bool = False) -> str:
    """Ensemble mean + 90 % interval for the newest run of one gauge.

    `with_observed` exists only for the internal verification dashboard; the
    customer dashboard never asks for `observed_cfs`.
    """
    extra_select = "\n    r.observed_cfs" if with_observed else ""
    extra_out = "\n  src.observed_cfs" if with_observed else ""
    return f"""WITH src AS (
  SELECT
    {TIME_EXPR} AS ts,
    r.mean_cfs,
    r.p05_cfs,
    r.p95_cfs{extra_select}
  FROM public.river_forecast r
  WHERE
    r.group_id = '{GID}'
    AND r.source = 'live'
    AND r.gauge = {gauge_expr}
    AND r.forecast_date = (
      SELECT MAX(f.forecast_date)
      FROM public.river_forecast f
      WHERE f.group_id = '{GID}' AND f.source = 'live'
        AND f.gauge = {gauge_expr}
    )
)
SELECT
  src.ts AS "time",
  src.mean_cfs,
  src.p05_cfs,
  src.p95_cfs{extra_out}
FROM src
WHERE $__timeFilter(src.ts)
ORDER BY src.ts"""


MAIN_SQL = series_sql("'$gauge'")

PROB_HIGH_SQL = f"""WITH src AS (
  SELECT
    {TIME_EXPR} AS ts,
    r.prob_above_p90,
    r.clim_p90_cfs
  FROM public.river_forecast r
  WHERE
    r.group_id = '{GID}'
    AND r.source = 'live'
    AND r.gauge = '$gauge'
    AND r.forecast_date = {LATEST_RUN_FOR_GAUGE}
)
SELECT
  src.ts AS "time",
  src.prob_above_p90,
  src.clim_p90_cfs
FROM src
WHERE $__timeFilter(src.ts)
ORDER BY src.ts"""

PROB_LOW_SQL = f"""WITH src AS (
  SELECT
    {TIME_EXPR} AS ts,
    r.prob_below_p10,
    r.clim_p10_cfs
  FROM public.river_forecast r
  WHERE
    r.group_id = '{GID}'
    AND r.source = 'live'
    AND r.gauge = '$gauge'
    AND r.forecast_date = {LATEST_RUN_FOR_GAUGE}
)
SELECT
  src.ts AS "time",
  src.prob_below_p10,
  src.clim_p10_cfs
FROM src
WHERE $__timeFilter(src.ts)
ORDER BY src.ts"""

# Column names are spelled for a customer (sales review) but kept short enough
# to FIT their column: a right-aligned Grafana column ellipsises from the LEFT,
# so "Probability of Unusually High Flow" in a 175px column renders as
# "...ity of Unusually High Flow", which is worse than a shorter label.
DATA_TABLE_SQL = f"""SELECT
  to_char(valid_date, 'YYYY-MM-DD')   AS "Forecast Date (Local)",
  lead_day                            AS "Lead Day",
  round(mean_cfs::numeric, 0)         AS "Ensemble Mean Flow",
  round(p05_cfs::numeric, 0)          AS "90% Interval Low",
  round(p95_cfs::numeric, 0)          AS "90% Interval High",
  prob_above_p90                      AS "Prob. Unusually High",
  prob_below_p10                      AS "Prob. Unusually Low",
  round(clim_p90_cfs::numeric, 0)     AS "Hist. 90th Percentile",
  round(clim_p10_cfs::numeric, 0)     AS "Hist. 10th Percentile"
FROM public.river_forecast
WHERE
  group_id = '{GID}'
  AND source = 'live'
  AND gauge = '$gauge'
  AND forecast_date = {LATEST_RUN_FOR_GAUGE}
ORDER BY lead_day"""

# Provenance of the displayed run, as one sentence for the header.
#
# This REPLACED a row of six stat tiles (Local Time / Run Date / Generated /
# Status / Anchor / Snow Age).  Five of the six only repeated this sentence in a
# much larger font, and the sixth was a clock that reads 3 am for a reader in
# another timezone.  The one tile that carried information the sentence did not
# was the stale flag, so it is now part of the sentence — and rendered in
# orange when the gauge is behind the newest run, because that is the case a
# reader must not miss (a gauge missing from the latest run keeps its previous
# forecast and must not look current).
#
# It is a template variable rather than a panel because a text panel can
# interpolate a variable but cannot run a query.
MODEL_INPUTS_SQL = f"""WITH r AS (
  SELECT
    f.forecast_date,
    f.generated_utc,
    f.anchor_day,
    f.gridmet_newest_day,
    f.snodas_age_days,
    f.members,
    -- Staleness has TWO causes and both must show, because they look identical
    -- on the chart:
    --   (a) THIS gauge is behind the newest run (the others succeeded)  ->
    --       days_behind > 0;
    --   (b) the whole group is behind (every site failed today)         ->
    --       days_behind = 0 but the run itself is old.
    -- A run older than *yesterday* whose slot has already passed today is
    -- stale; before 09:15 local (16:15 UTC) today's run does not exist yet, so
    -- yesterday's is correct and must NOT be flagged.
    (NOW() AT TIME ZONE '{LOCAL_TZ}')::date - f.forecast_date AS run_age_days,
    (NOW() AT TIME ZONE '{LOCAL_TZ}')::time > TIME '09:30'   AS slot_passed,
    ({LATEST_RUN_IN_GROUP} - f.forecast_date)                AS group_behind
  FROM public.river_forecast f
  WHERE f.group_id = '{GID}' AND f.source = 'live' AND f.gauge = '$gauge'
  ORDER BY f.forecast_date DESC, f.lead_day
  LIMIT 1
), s AS (
  SELECT
    r.*,
    GREATEST(
      COALESCE(group_behind, 0),
      CASE WHEN run_age_days >= 2 THEN run_age_days
           WHEN run_age_days = 1 AND slot_passed THEN 1
           ELSE 0 END
    ) AS days_behind
  FROM r
)
SELECT
  'Forecast issued: ' || to_char(
       generated_utc AT TIME ZONE '{LOCAL_TZ}',
       'Mon FMDD, YYYY, FMHH12:MI AM')
  -- MST/MDT derived from the local offset rather than hardcoded, so the header
  -- stays correct through the March and November clock changes.
  || ' ' || CASE
       WHEN (generated_utc AT TIME ZONE '{LOCAL_TZ}')
            - (generated_utc AT TIME ZONE 'UTC') = INTERVAL '-6 hours'
       THEN 'MDT' ELSE 'MST' END
  -- PLAIN TEXT ONLY.  Grafana HTML-escapes a variable's value when the text
  -- panel interpolates it, so an entity or a <span> here renders as literal
  -- markup ("&amp;nbsp;", "<span ...").  Emphasis is therefore carried by the
  -- enclosing <div> in TITLE_HTML, never by markup inside the value.
  || '  |  anchored '
  || COALESCE(to_char(anchor_day, 'Mon FMDD, YYYY'), 'n/a')
  || '  |  observed weather to '
  || COALESCE(to_char(gridmet_newest_day, 'Mon FMDD, YYYY'), 'n/a')
  || '  |  snow map '
  || COALESCE(snodas_age_days::text, 'n/a') || ' day(s) old'
  || '  |  ' || COALESCE(members::text, 'n/a')
  || ' ensemble members'
FROM s"""

# The model author's reliability note, verbatim, emitted only when the run was
# degraded (newest USGS value more than 3 days old).  Returns '' otherwise, so
# the header line it sits in collapses to nothing on a healthy run.
#
# `usgs_age_days` / `degraded` are sent by runDiffy once the loader passes
# det["status"].  Until then they are NULL and we fall back to
# forecast_date - anchor_day, which reproduces the two known cases exactly
# (Pine Creek ran with a 4- and a 5-day-old anchor on 2026-11-30 / 12-01).
# The one "pay attention" line in the header.  It carries BOTH reasons a run can
# mislead, as plain text (see the escaping note in MODEL_INPUTS_SQL — markup
# inside a variable value renders literally), emphasis coming from the wrapping
# <div> in TITLE_HTML.  Returns '' when the run is healthy, so nothing shows.
#
# Two conditions, because they look identical on the chart:
#   * the run is behind (this gauge missed a slot, or every site failed);
#   * the run was degraded — the model author's own flag, with their wording
#     reproduced exactly: "Observed flow unavailable for N days; the first days
#     of this forecast are less reliable."
WARNING_SQL = f"""WITH r AS (
  SELECT
    forecast_date,
    COALESCE(usgs_age_days, (forecast_date - anchor_day)) AS age,
    degraded,
    (NOW() AT TIME ZONE '{LOCAL_TZ}')::date - forecast_date AS run_age_days,
    (NOW() AT TIME ZONE '{LOCAL_TZ}')::time > TIME '09:30'  AS slot_passed,
    ({LATEST_RUN_IN_GROUP} - forecast_date)                 AS group_behind
  FROM public.river_forecast
  WHERE group_id = '{GID}' AND source = 'live' AND gauge = '$gauge'
  ORDER BY forecast_date DESC, lead_day
  LIMIT 1
), s AS (
  SELECT
    r.*,
    GREATEST(
      COALESCE(group_behind, 0),
      CASE WHEN run_age_days >= 2 THEN run_age_days
           WHEN run_age_days = 1 AND slot_passed THEN 1
           ELSE 0 END
    ) AS days_behind
  FROM r
)
SELECT
  NULLIF(
    concat_ws('   ',
      CASE WHEN days_behind > 0 THEN
        'Showing the forecast made ' || to_char(forecast_date, 'Mon FMDD, YYYY')
        || ' (' || days_behind || ' day(s) behind the newest run).'
      END,
      CASE WHEN COALESCE(degraded, age > 3) THEN
        'Observed flow unavailable for ' || age || ' days; the first days of '
        || 'this forecast are less reliable.'
      END
    ),
    ''
  ) AS "run_warning"
FROM s"""

# Observed USGS daily mean flow for the window the newest run was conditioned
# on (D-30 .. D-1).  A NULL cfs is a day USGS did not publish — the chart draws
# it as a GAP, never as zero.
#
# This is the model's INPUT history, so it does not overlap the forecast days
# and can never be read as a verification of the forecast; it answers "where has
# the river been, and does the forecast start from there?".
OBSERVED_SQL = f"""WITH run AS (
  SELECT MAX(forecast_date) AS d
  FROM public.river_forecast
  WHERE group_id = '{GID}' AND source = 'live' AND gauge = '$gauge'
), src AS (
  SELECT
    ((o.obs_date::timestamp + INTERVAL '12 hours')
       AT TIME ZONE '{LOCAL_TZ}') AS ts,
    o.cfs AS observed_cfs
  FROM public.river_observed o
  WHERE
    o.group_id = '{GID}'
    AND o.gauge = '$gauge'
    AND o.obs_date >= (SELECT d FROM run) - 30
    AND o.obs_date <  (SELECT d FROM run)
)
SELECT
  src.ts AS "time",
  src.observed_cfs
FROM src
WHERE $__timeFilter(src.ts)
ORDER BY src.ts"""

VERIFY_CHART_SQL = f"""WITH src AS (
  SELECT
    {TIME_EXPR} AS ts,
    r.mean_cfs,
    r.p05_cfs,
    r.p95_cfs,
    r.observed_cfs
  FROM public.river_forecast r
  WHERE
    r.group_id = '{GID}'
    AND r.gauge = '$gauge'
    AND r.source = 'past_record'
    AND r.lead_day = $verify_lead
)
SELECT
  src.ts AS "time",
  src.mean_cfs,
  src.p05_cfs,
  src.p95_cfs,
  src.observed_cfs
FROM src
WHERE $__timeFilter(src.ts)
ORDER BY src.ts"""

VERIFY_TABLE_SQL = f"""SELECT
  lead_day                                                    AS "Lead Day",
  count(*)                                                    AS "Scored Days",
  round(avg(mean_cfs - observed_cfs)::numeric, 1)             AS "Bias",
  round(avg(abs(mean_cfs - observed_cfs))::numeric, 1)        AS "MAE",
  round((avg(abs(mean_cfs - observed_cfs))
         / NULLIF(avg(observed_cfs), 0) * 100)::numeric, 1)   AS "MAE (% of observed)"
FROM public.river_forecast
WHERE
  group_id = '{GID}'
  AND gauge = '$gauge'
  AND source = 'past_record'
  AND scored
  AND observed_cfs IS NOT NULL
  AND mean_cfs IS NOT NULL
GROUP BY lead_day
ORDER BY lead_day"""

# ---------------------------------------------------------------------------
# Marketing-free wording.  These strings are the binding wording rules from the
# model author: "chance of unusually high (low) flow for this time of year",
# relative to the gauge's own history — never flood risk, never an alert.
# ---------------------------------------------------------------------------

# Customer-facing palette.
#
# THEME RULE (learned the hard way, 2026-12-03): the sales mockup is a light -
# theme render, but this Grafana is dark.  A navy-on-white palette is invisible
# on a dark canvas.  So:
#   * headings use one brand blue that reads on both (#3274D9, the same value
#     the Manson / Port Everglades title panels already use in this estate);
#   * body copy sets NO colour, so it inherits the theme foreground and is
#     legible in either theme;
#   * "muted" is opacity, not a grey — a grey tuned for white is unreadable on
#     #181b1f;
#   * the section bar is a solid navy fill with white text, which is
#     theme-independent.
BRAND_ACCENT = "#3274D9"
BRAND_BAR = "#0d2a46"
BRAND_WARN = "#E08A3C"

SECONDARY_LINE = "opacity:.92;"
MUTED_LINE = "opacity:.72;"

# Page header.  Three deliberate changes from the first revision (sales
# review, 2026-12-03):
#   * the product name leads, and is a restrained navy with letter-spacing
#     rather than a 30px bright-blue block — the SkyWind brand line is what a
#     customer should read first;
#   * the gauge name is promoted onto the second line instead of living only in
#     a variable chip, because that is what a customer is looking for;
#   * the run's issue time is a sentence ("Forecast issued: ...") rather than
#     "Model inputs: Run 2026-12-02 \u00b7 generated ...", which read like a
#     debug log.  Every provenance field the model author required
#     (generated_utc, anchor_day, gridmet_newest_day, snodas_age_days, member
#     count) is still present — phrased for a reader, not an engineer.
TITLE_HTML = f"""<div style="padding:4px 8px 2px 8px;">
<div style="font-size:22px;font-weight:700;letter-spacing:.2px;color:{BRAND_ACCENT};line-height:1.2;">SkyWind River Flow Forecasts</div>
<div style="font-size:15px;font-weight:600;margin-top:7px;line-height:1.35;{SECONDARY_LINE}">
${{gauge:text}}<span style="opacity:.45;"> &nbsp;|&nbsp; </span>15-Day Daily River Flow Forecast<span style="opacity:.45;"> &nbsp;|&nbsp; </span>Cubic Feet Per Second (cfs)</div>
<div style="font-size:13px;margin-top:5px;line-height:1.4;{MUTED_LINE}">${{model_inputs}}</div>
<div style="font-size:13px;font-weight:700;margin-top:5px;line-height:1.4;color:{BRAND_WARN};">${{run_warning}}</div>
</div>"""

# The old full-width caveat block, re-cut as the compact panel the mockup
# places beside the chart.  The two paragraphs are the sales team's wording,
# verbatim (2026-12-03 review); "90% prediction interval" is their preferred
# term and is unambiguous, so it is adopted here and in the legend, with the
# 5th-to-95th definition kept alongside the numbers.
#
# The three short lines at the bottom are NOT optional marketing copy and are
# deliberately kept out of the prose above so they cannot be edited away by
# accident:
#   * "forecast flow only" — this dashboard is forecast-only, unlike the
#     internal companion;
#   * "not yet been scored" — the model author requires that a live forecast
#     never imply it has been verified (the 2021-2025 record is the tested
#     result, and it is not loaded);
#   * "all dates and times are local" — the brief requires local, not UTC.
# They are rendered at lower opacity so the customer-facing prose still leads.
# Two SEPARATE panels on the right of the chart (2026-12-03): the review asked
# for "Reading the Forecast" and "Forecast Methodology" as two boxes rather
# than one stacked card, so each is its own text panel with its own height.
# Copy is the sales team's approved wording, verbatim.
#
# The small print that used to sit under these ("forecast flow only / not yet
# scored / all times local") was removed from the page at the product owner's
# request.  The "not yet been scored" point is the one with a contractual
# origin — the model author requires that a live forecast never imply it has
# been verified — so it was moved into the chart's tooltip rather than deleted
# outright: see the main chart `description`.
READING_HTML = f"""<div style="padding:2px 10px;font-size:12.5px;line-height:1.5;">
<div style="font-size:14px;font-weight:700;color:{BRAND_ACCENT};margin-bottom:6px;">Reading the Forecast</div>
<p style="margin:0;">The solid blue line shows the predicted daily mean river flow. The shaded area represents the 90% prediction interval. The orange dashed line marks today.</p>
</div>"""

METHODOLOGY_HTML = f"""<div style="padding:2px 10px;font-size:12.5px;line-height:1.5;">
<div style="font-size:14px;font-weight:700;color:{BRAND_ACCENT};margin-bottom:6px;">Forecast Methodology</div>
<p style="margin:0;">The 15-day forecast is generated from a single model run using 1,000 ensemble members. Forecast accuracy in snow-fed river basins is generally higher during the snowmelt season. River ice may affect winter flow predictions.</p>
</div>"""

# Section banner.  Grafana cannot colour a native row header, so the section
# dividers are HTML text panels to get the navy bar in the mockup.  Trade-off:
# they are not collapsible, unlike the `row` panels they replace.
SECTION_HTML = (
    '<div style="background:%s;color:#ffffff;padding:5px 10px;'
    'border-radius:3px;font-size:15px;font-weight:600;letter-spacing:.3px;'
    'line-height:1.3;">%s</div>'
)

# Section headings and the two probability captions.  Simplified wording
# (sales review): "Probability of Unusually High Flow" rather than "Chance of
# Unusually High Flow for This Time of Year" in the heading, with the full
# meaning kept in the caption underneath.  The binding phrase the model author
# required ("for this time of year", relative to the gauge's own climatology,
# never flood risk) is preserved in the caption, not dropped.
SECTION_FORECAST = "15-Day River Flow Forecast"
SECTION_GAUGES = "River Gauge Forecasts"
PROB_HIGH_TITLE = "Probability of Unusually High Flow"
PROB_LOW_TITLE = "Probability of Unusually Low Flow"
PROB_HIGH_CAPTION = (
    "Probability that daily mean river flow exceeds the historical 90th "
    "percentile for this time of year."
)
PROB_LOW_CAPTION = (
    "Probability that daily mean river flow falls below the historical 10th "
    "percentile for this time of year."
)

PROB_HIGH_DESC = (
    "Chance that the daily mean flow on that day is unusually high FOR THIS "
    "TIME OF YEAR, relative to this gauge's own climatology (shown as the "
    "right-hand axis, the 90th percentile flow). 0.10 is the no-forecast "
    "baseline; a value of 0.40 means four times as likely as usual for the "
    "date. This is not a flood probability, not flood risk and not an alert: "
    "it is a comparison with this gauge's normal flow."
)
PROB_LOW_DESC = (
    "Chance that the daily mean flow on that day is unusually low FOR THIS "
    "TIME OF YEAR, relative to this gauge's own climatology (shown as the "
    "right-hand axis, the 10th percentile flow). 0.10 is the no-forecast "
    "baseline. This is not a drought or flood alert; it is a comparison with "
    "this gauge's normal flow."
)

LIVE_NOTE_HTML = """<div style="padding:2px 8px;font-size:13px;line-height:1.5;">
<b>INTERNAL — the only river view that draws measured flow.</b> The customer
dashboard (<code>river_flow-grp_river</code>) is forecast-only, the same as every
other customer product.
<br><b>What the orange line is.</b> Observed USGS daily mean flow for the 30
days the newest run was conditioned on (D&minus;30 to D&minus;1). That is the
model's <i>input</i> history, so it ends the day before the forecast starts and
never overlaps it: it shows whether the forecast begins from where the river
actually is, not how skilful the forecast was. Gaps are days USGS published
nothing &mdash; usually ice at these gauges &mdash; and are drawn as gaps, never
as zero.
<br><b>Caveat on the orange line.</b> Recent USGS values are
<i>provisional</i>, and in winter many are USGS <i>estimates</i> computed from a
rating curve through ice, so a winter value can be wrong by tens of percent
without looking wrong. Judge a bad-looking forecast against the gap pattern
before concluding the model is at fault: a missing day upstream of an outsized
forecast is the usual explanation.
</div>"""

VERIFY_NOTE_HTML = """<div style="padding:2px 8px;font-size:13px;line-height:1.5;">
<b>INTERNAL ONLY &mdash; this is the only river view that draws observations.</b>
The customer dashboard (<code>river_flow-grp_river</code>) is forecast-only, the
same as every other customer product. Everything below reads
<code>source&nbsp;=&nbsp;'past_record'</code>, which is not loaded into
<code>river_forecast</code> yet, so these panels are empty until it is.
<br><b>Provenance of that record, so it is not mistaken for a live forecast:</b>
it was produced in <b>November 2026</b> using only the data that was available
on each date &mdash; GEFS as issued, observed weather to D&minus;3, and the snow
map of the day &mdash; <i>except</i> that the flow history it starts from is the
USGS record as later approved. It was not issued at the time and its forecasts
were not published in real time.
</div>"""

# ---------------------------------------------------------------------------
# Panel construction helpers
# ---------------------------------------------------------------------------


def build_title_panel() -> dict:
    return {
        "datasource": PG_DS,
        "fieldConfig": {"defaults": {}, "overrides": []},
        "gridPos": {"h": 4, "w": 24, "x": 0, "y": 0},
        "id": ID_TITLE,
        "options": {
            "code": {"language": "html", "showLineNumbers": False,
                     "showMiniMap": False},
            "content": TITLE_HTML,
            "mode": "html",
        },
        "title": "",
        "type": "text",
    }


def build_text_panel(panel_id: int, html: str, y: int, h: int) -> dict:
    return {
        "datasource": PG_DS,
        "fieldConfig": {"defaults": {}, "overrides": []},
        "gridPos": {"h": h, "w": 24, "x": 0, "y": y},
        "id": panel_id,
        "options": {
            "code": {"language": "html", "showLineNumbers": False,
                     "showMiniMap": False},
            "content": html,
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


def build_section_banner(panel_id: int, title: str, y: int) -> dict:
    """Navy section bar for the CUSTOMER page.

    A native `row` panel cannot be coloured, and the sales mockup asks for a
    dark bar between sections, so this is an HTML text panel.  It costs the
    collapse affordance — acceptable on a 3-section page a customer reads top
    to bottom, and the internal dashboard keeps real `row` panels.
    """
    return build_text_panel(
        panel_id, SECTION_HTML % (BRAND_BAR, title), y, 2)


def build_caption(panel_id: int, heading: str, caption: str, grid: dict) -> dict:
    """Heading + one-line caption sitting directly above a chart.

    The mockup wants the caption visible, and a Grafana panel title cannot hold
    a second line, so the heading and its caption are one HTML block and the
    chart below drops its own title.
    """
    html = (
        f'<div style="padding:2px 4px;">'
        f'<div style="font-size:15px;font-weight:700;color:{BRAND_ACCENT};'
        f'line-height:1.3;">{heading}</div>'
        f'<div style="font-size:12.5px;margin-top:3px;{MUTED_LINE}'
        f'line-height:1.35;">{caption}</div></div>'
    )
    panel = build_text_panel(panel_id, html, grid["y"], grid["h"])
    panel["gridPos"] = grid
    return panel


def build_band_overrides(mean_label: str,
                         with_observed: bool = False,
                         observed_label: str = "Observed daily mean flow",
                         show_points: bool = True) -> list[dict]:
    """90 % interval band + mean, using the tide charts' band grammar.

    The observed series is opt-in and only the internal verification dashboard
    asks for it.
    """
    overrides = [
        {
            "matcher": {"id": "byName", "options": "mean_cfs"},
            "properties": [
                {"id": "displayName", "value": mean_label},
                {"id": "unit", "value": FLOW_UNIT},
                {"id": "decimals", "value": 0},
                {"id": "color", "value": {"mode": "fixed",
                                          "fixedColor": "blue"}},
                {"id": "custom.lineStyle", "value": {"fill": "solid"}},
                {"id": "custom.lineWidth", "value": 2},
                {"id": "custom.fillOpacity", "value": 0},
                {"id": "custom.showPoints",
                 "value": "always" if show_points else "never"},
                {"id": "custom.pointSize", "value": 5},
            ],
        },
        {
            "matcher": {"id": "byName", "options": "p95_cfs"},
            "properties": [
                # One legend entry for the whole band, as in the mockup: the two
                # bounds are the same visual object, and naming both halves
                # cluttered the legend without adding information.  The lower
                # bound is hidden from the legend but kept in the tooltip.
                {"id": "displayName",
                 "value": "90% Prediction Interval (5th to 95th percentile)"},
                {"id": "unit", "value": FLOW_UNIT},
                {"id": "decimals", "value": 0},
                {"id": "color", "value": {"mode": "fixed",
                                          "fixedColor": "light-blue"}},
                {"id": "custom.lineStyle",
                 "value": {"dash": [10, 10], "fill": "dash"}},
                {"id": "custom.lineWidth", "value": 1},
                # The band: fill from the upper bound down to the lower bound.
                # Never reorder/clamp — an asymmetric ensemble is information.
                {"id": "custom.fillBelowTo", "value": "p05_cfs"},
                {"id": "custom.fillOpacity", "value": 12},
                {"id": "custom.showPoints", "value": "auto"},
            ],
        },
        {
            "matcher": {"id": "byName", "options": "p05_cfs"},
            "properties": [
                {"id": "displayName", "value": "90% interval (lower bound)"},
                {"id": "unit", "value": FLOW_UNIT},
                {"id": "decimals", "value": 0},
                {"id": "color", "value": {"mode": "fixed",
                                          "fixedColor": "light-blue"}},
                {"id": "custom.lineStyle",
                 "value": {"dash": [10, 10], "fill": "dash"}},
                {"id": "custom.lineWidth", "value": 1},
                {"id": "custom.fillOpacity", "value": 0},
                {"id": "custom.showPoints", "value": "auto"},
                # Legend carries the band once, via p95; tooltip keeps both.
                {"id": "custom.hideFrom",
                 "value": {"legend": True, "tooltip": False, "viz": False}},
            ],
        },
    ]
    if with_observed:
        overrides.append({
            "matcher": {"id": "byName", "options": "observed_cfs"},
            "properties": [
                {"id": "displayName", "value": observed_label},
                {"id": "unit", "value": FLOW_UNIT},
                {"id": "decimals", "value": 0},
                {"id": "color", "value": {"mode": "fixed",
                                          "fixedColor": "orange"}},
                {"id": "custom.lineStyle", "value": {"fill": "solid"}},
                {"id": "custom.lineWidth", "value": 2},
                {"id": "custom.fillOpacity", "value": 0},
                {"id": "custom.showPoints", "value": "always"},
                # Observed gaps (ice, USGS outages) are not drawn as zero and
                # never interpolated.
                {"id": "custom.spanNulls", "value": False},
                {"id": "custom.insertNulls", "value": False},
            ],
        })
    return overrides


def build_series_panel(panel_id: int, title: str, sql: str, grid: dict,
                       overrides: list[dict], axis_label: str,
                       description: str | None = None,
                       show_legend: bool = True,
                       time_from: str | None = None,
                       extra_targets: list[str] | None = None) -> dict:
    """A native Grafana timeseries panel, i.e. the same uPlot every panel uses.

    `extra_targets` are additional queries plotted on the same axis (refIds B,
    C, ...).  Grafana merges them by timestamp, which is how the observed
    history is laid down beside the forecast band without any UNION.
    """
    panel = {
        "datasource": PG_DS,
        "fieldConfig": {
            "defaults": {
                "color": {"mode": "palette-classic"},
                "custom": {
                    "axisBorderShow": False,
                    "axisCenteredZero": False,
                    "axisColorMode": "text",
                    "axisLabel": axis_label,
                    "axisPlacement": "auto",
                    "barAlignment": 0,
                    "barWidthFactor": 0.6,
                    "drawStyle": "line",
                    "fillOpacity": 0,
                    "gradientMode": "none",
                    "hideFrom": {"legend": False, "tooltip": False,
                                 "viz": False},
                    "insertNulls": False,
                    "lineInterpolation": "linear",
                    "lineWidth": 2,
                    "pointSize": 5,
                    "scaleDistribution": {"type": "linear"},
                    "showPoints": "always",
                    "spanNulls": False,
                    "stacking": {"group": "A", "mode": "none"},
                    "thresholdsStyle": {"mode": "off"},
                },
                "mappings": [],
                "thresholds": {
                    "mode": "absolute",
                    "steps": [{"color": "green", "value": None}],
                },
                "unit": FLOW_UNIT,
            },
            "overrides": overrides,
        },
        "gridPos": grid,
        "id": panel_id,
        "options": {
            "legend": {"calcs": [], "displayMode": "list",
                       "placement": "bottom", "showLegend": show_legend},
            "tooltip": {"mode": "multi", "sort": "none"},
        },
        "targets": [
            {
                "datasource": PG_DS,
                "editorMode": "code",
                "format": "time_series",
                "rawQuery": True,
                "rawSql": sql,
                "refId": "A",
            }
        ] + [
            {
                "datasource": PG_DS,
                "editorMode": "code",
                "format": "time_series",
                "rawQuery": True,
                "rawSql": extra,
                "refId": chr(ord("B") + i),
            }
            for i, extra in enumerate(extra_targets or [])
        ],
        "title": title,
        "type": "timeseries",
    }
    if description:
        panel["description"] = description
    if time_from:
        panel["timeFrom"] = time_from
        panel["timeShift"] = None
        panel["hideTimeOverride"] = False
    return panel


def build_probability_panel(panel_id: int, title: str, sql: str, grid: dict,
                            prob_field: str, clim_field: str,
                            description: str) -> dict:
    """Probability (left axis, 0-1) with its climatological flow reference on
    the right axis, plus an explicit no-forecast (0.10) baseline line."""
    neutral = "0.10 AS neutral_chance"
    # Inject the constant baseline into the final projection.
    sql = sql.replace(
        "  src.prob_above_p90," if prob_field == "prob_above_p90"
        else "  src.prob_below_p10,",
        (f"  src.{prob_field},\n  {neutral},"),
    )
    overrides = [
        {
            "matcher": {"id": "byName", "options": prob_field},
            "properties": [
                {"id": "displayName",
                 "value": "Chance of unusually high flow"
                 if prob_field == "prob_above_p90"
                 else "Chance of unusually low flow"},
                {"id": "unit", "value": "percentunit"},
                {"id": "decimals", "value": 0},
                {"id": "min", "value": 0},
                {"id": "max", "value": 1},
                {"id": "color", "value": {"mode": "fixed",
                                          "fixedColor": "blue"}},
                {"id": "custom.axisPlacement", "value": "left"},
                {"id": "custom.axisLabel", "value": ""},
                {"id": "custom.lineWidth", "value": 2},
                {"id": "custom.lineStyle", "value": {"fill": "solid"}},
                # These probabilities sit near zero in a normal December, so the
                # fill carries the signal on a 0-1 axis.
                {"id": "custom.fillOpacity", "value": 25},
            ],
        },
        {
            "matcher": {"id": "byName", "options": "neutral_chance"},
            "properties": [
                {"id": "displayName",
                 "value": "No-forecast baseline (0.10)"},
                {"id": "unit", "value": "percentunit"},
                {"id": "min", "value": 0},
                {"id": "max", "value": 1},
                {"id": "color", "value": {"mode": "fixed",
                                          "fixedColor": "text"}},
                {"id": "custom.axisPlacement", "value": "left"},
                {"id": "custom.lineStyle",
                 "value": {"dash": [6, 6], "fill": "dash"}},
                {"id": "custom.lineWidth", "value": 1},
                {"id": "custom.fillOpacity", "value": 0},
                {"id": "custom.showPoints", "value": "never"},
            ],
        },
        {
            "matcher": {"id": "byName", "options": clim_field},
            "properties": [
                {"id": "displayName",
                 "value": "Climatological 90th percentile flow (the "
                          "'unusually high' reference)"
                 if clim_field == "clim_p90_cfs"
                 else "Climatological 10th percentile flow (the "
                      "'unusually low' reference)"},
                {"id": "unit", "value": FLOW_UNIT},
                {"id": "decimals", "value": 0},
                {"id": "color", "value": {"mode": "fixed",
                                          "fixedColor": "purple"}},
                {"id": "custom.axisPlacement", "value": "right"},
                # No axis label here: a 12-wide panel clips a rotated label, and
                # the legend already names this series in full.
                {"id": "custom.axisLabel", "value": ""},
                {"id": "custom.lineStyle",
                 "value": {"dash": [4, 4], "fill": "dash"}},
                {"id": "custom.lineWidth", "value": 1},
                {"id": "custom.fillOpacity", "value": 0},
                {"id": "custom.showPoints", "value": "never"},
            ],
        },
    ]
    panel = build_series_panel(
        panel_id, title, sql, grid, overrides,
        # No axis label: the caption above the panel names the quantity, the
        # ticks are already 0-100%, and a rotated label in a 12-wide panel gets
        # clipped to a few characters.
        axis_label="",
        description=description,
    )
    # NOTE: min/max must stay on the probability FIELD, not on the panel
    # defaults — defaults apply to every field, which would clamp the
    # climatology series (hundreds of cfs) to 0..1 and hide it.
    panel["fieldConfig"]["defaults"]["unit"] = "percentunit"
    return panel


def build_data_table(y: int) -> dict:
    """Forecast table, styled like the customer tide table.

    Readability changes from the sales review: every column named explicitly
    (no regex guesswork, which had started to misfire once "Probability of
    Unusually High Flow" also ended in "Flow"), a wider date column, right-
    aligned numbers, and a taller row height.
    """
    flow_cols = ("Ensemble Mean Flow", "90% Interval Low",
                 "90% Interval High", "Hist. 90th Percentile",
                 "Hist. 10th Percentile")
    prob_cols = ("Prob. Unusually High", "Prob. Unusually Low")

    overrides = [
        {
            "matcher": {"id": "byName", "options": name},
            "properties": [
                {"id": "unit", "value": FLOW_UNIT},
                {"id": "decimals", "value": 0},
                {"id": "custom.align", "value": "right"},
                {"id": "custom.width", "value": 160},
            ],
        }
        for name in flow_cols
    ] + [
        {
            "matcher": {"id": "byName", "options": name},
            "properties": [
                {"id": "unit", "value": "percentunit"},
                {"id": "decimals", "value": 0},
                {"id": "custom.align", "value": "right"},
                {"id": "custom.width", "value": 172},
            ],
        }
        for name in prob_cols
    ] + [
        {
            "matcher": {"id": "byName", "options": "Forecast Date (Local)"},
            "properties": [
                {"id": "custom.align", "value": "left"},
                {"id": "custom.width", "value": 168},
            ],
        },
        {
            "matcher": {"id": "byName", "options": "Lead Day"},
            "properties": [
                {"id": "decimals", "value": 0},
                {"id": "custom.align", "value": "center"},
                {"id": "custom.width", "value": 96},
            ],
        },
        # Colour the two probability columns so a day that stands out is
        # findable without reading every number.  Relative to the date's own
        # climatology: 0.10 is neutral, not zero.
        {
            "matcher": {"id": "byName",
                        "options": "Prob. Unusually High"},
            "properties": [
                {"id": "custom.cellOptions",
                 "value": {"type": "color-background", "mode": "basic"}},
                {"id": "thresholds",
                 "value": {"mode": "absolute", "steps": [
                     {"color": "transparent", "value": None},
                     {"color": "rgba(242, 204, 143, 0.45)", "value": 0.2},
                     {"color": "rgba(242, 153, 74, 0.55)", "value": 0.4},
                 ]}},
            ],
        },
        {
            "matcher": {"id": "byName",
                        "options": "Prob. Unusually Low"},
            "properties": [
                {"id": "custom.cellOptions",
                 "value": {"type": "color-background", "mode": "basic"}},
                {"id": "thresholds",
                 "value": {"mode": "absolute", "steps": [
                     {"color": "transparent", "value": None},
                     {"color": "rgba(143, 190, 242, 0.45)", "value": 0.2},
                     {"color": "rgba(74, 144, 226, 0.55)", "value": 0.4},
                 ]}},
            ],
        },
    ]

    return {
        "datasource": PG_DS,
        "description": (
            "One row per forecast day for the newest run of the selected "
            "gauge. The two probability columns are relative to this gauge's "
            "own climatology for the date (shown alongside); 0.10 is the "
            "no-forecast baseline. Forecast values only — no measured flow."
        ),
        "fieldConfig": {
            "defaults": {
                "color": {"mode": "thresholds"},
                "custom": {
                    "align": "auto",
                    "cellOptions": {"type": "auto"},
                    "filterable": False,
                    "inspect": False,
                },
                "mappings": [],
                "thresholds": {
                    "mode": "absolute",
                    "steps": [{"color": "text", "value": None}],
                },
            },
            "overrides": overrides,
        },
        "gridPos": {"h": 9, "w": 24, "x": 0, "y": y},
        "id": ID_DATA_TABLE,
        "options": {
            "cellHeight": "md",
            "footer": {"countRows": False, "fields": "", "reducer": ["sum"],
                       "show": False},
            "showHeader": True,
        },
        "targets": [
            {
                "datasource": PG_DS,
                "editorMode": "code",
                "format": "table",
                "rawQuery": True,
                "rawSql": DATA_TABLE_SQL,
                "refId": "A",
            }
        ],
        "title": "Daily Forecast Data — ${gauge:text}",
        "type": "table",
    }


def build_selection_vars(with_verify_lead: bool = False) -> dict:
    """Template variables.

    `verify_lead` belongs to the internal verification dashboard only — a lead
    day selector on a forecast-only customer page would be a control with no
    effect.
    """
    pg = PG_DS

    gauge_sql = (
        "SELECT DISTINCT gauge AS __value, locname AS __text\n"
        "FROM public.river_forecast\n"
        f"WHERE group_id = '{GID}' AND source = 'live'\n"
        "ORDER BY locname"
    )

    variables = [
        {
            "current": {"text": DEFAULT_GAUGE_TEXT, "value": DEFAULT_GAUGE},
            "datasource": pg,
            "definition": gauge_sql,
            "hide": 0,
            "includeAll": False,
            "label": "Gauge",
            "multi": False,
            "name": "gauge",
            "options": [],
            "query": gauge_sql,
            "refresh": 2,
            "regex": "",
            "sort": 0,
            "type": "query",
        },
    ]

    if with_verify_lead:
        variables.append({
            "current": {"text": "1", "value": "1"},
            "hide": 0,
            "includeAll": False,
            "label": "Verification lead (days)",
            "multi": False,
            "name": "verify_lead",
            "options": [
                {"selected": v == 1, "text": str(v), "value": str(v)}
                for v in range(15)
            ],
            "query": ",".join(str(v) for v in range(15)),
            "type": "custom",
        })

    variables += [
        {
            "current": {"text": "", "value": ""},
            "datasource": pg,
            "definition": MODEL_INPUTS_SQL,
            "hide": 2,
            "includeAll": False,
            "label": "Model Inputs",
            "multi": False,
            "name": "model_inputs",
            "options": [],
            "query": MODEL_INPUTS_SQL,
            # refresh=1: re-evaluated on dashboard load, which is also
            # when it re-resolves $gauge (its parent variable).
            "refresh": 1,
            "regex": "",
            "sort": 0,
            "type": "query",
        },
        {
            "current": {"text": "", "value": ""},
            "datasource": pg,
            "definition": WARNING_SQL,
            "hide": 2,
            "includeAll": False,
            "label": "Run Warning",
            "multi": False,
            "name": "run_warning",
            "options": [],
            "query": WARNING_SQL,
            "refresh": 1,
            "regex": "",
            "sort": 0,
            "type": "query",
        },
        {
            "current": {"text": MODEL, "value": MODEL},
            "hide": 2,
            "includeAll": False,
            "label": "Model",
            "multi": False,
            "name": "river_model",
            "options": [{"selected": True, "text": MODEL, "value": MODEL}],
            "query": MODEL,
            "type": "custom",
        },
        {
            "current": {"text": LOCAL_TZ, "value": LOCAL_TZ},
            "hide": 2,
            "includeAll": False,
            "label": "Location Timezone",
            "multi": False,
            "name": "location_tz",
            "options": [{"selected": True, "text": LOCAL_TZ,
                         "value": LOCAL_TZ}],
            "query": LOCAL_TZ,
            "type": "custom",
        },
    ]

    return {"list": variables}


def build_annotations() -> dict:
    """A vertical 'today (local)' marker — the chart is day-resolution, so day 0
    needs to be visible rather than inferred from the axis."""
    return {
        "list": [
            {
                "builtIn": 1,
                "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                "enable": True,
                "hide": True,
                "iconColor": "rgba(0, 211, 255, 1)",
                "name": "Annotations & Alerts",
                "type": "dashboard",
            },
            {
                "builtIn": 0,
                "datasource": PG_DS,
                "enable": True,
                "hide": False,
                "iconColor": "orange",
                "name": "Today",
                "target": {
                    "datasource": PG_DS,
                    "editorMode": "code",
                    "format": "table",
                    "rawQuery": True,
                    "rawSql": (
                        "SELECT (CURRENT_DATE::timestamp + INTERVAL '12 hours') "
                        f"AT TIME ZONE '{LOCAL_TZ}' AS time, "
                        "'Today' AS text, 'today' AS tags"
                    ),
                    "refId": "Anno",
                },
            },
        ]
    }


def build_verification_panels() -> list[dict]:
    """Forecast-vs-observed panels for the INTERNAL dashboard.

    This is the only part of the river product that draws measured flow, which
    is why it is a separate provisioned file rather than a section of the
    customer dashboard (the same split the estate already uses for
    tide / wind / visibility verification).

    Two sections, because they answer two different questions:

      1. "Does today's forecast look right?" — the last 30 days of USGS daily
         mean flow (the model's own input history) running into the live
         forecast band.  Requested by the model author: "I have absolutely no
         idea if that looks good or bad".
      2. "How did the model do over 2021-2025?" — the past-record verification,
         still empty until source = 'past_record' is loaded.

    NOTE the observed line is the INPUT window (D-30..D-1) and so cannot
    overlap the forecast days.  It shows whether the forecast starts from
    reality; it is not a skill score.
    """
    row_live = build_row_panel(
        904, "Live: Observed (last 30 days) vs. Current Forecast", 0,
    )
    live_note = build_text_panel(40, LIVE_NOTE_HTML, y=1, h=5)
    live_chart = build_series_panel(
        41,
        "Observed Flow Into the Current Forecast — ${gauge:text}",
        MAIN_SQL,
        {"h": 12, "w": 24, "x": 0, "y": 6},
        build_band_overrides("Ensemble mean flow",
                             with_observed=True,
                             observed_label="Observed daily mean flow (USGS)"),
        axis_label="Daily mean flow (cfs)",
        description=(
            "Orange: observed USGS daily mean flow for the 30 days the newest "
            "run was conditioned on (D-30 to D-1), so it does not overlap the "
            "forecast. Gaps are days USGS published nothing — usually ice — "
            "and are drawn as gaps, never as zero. Blue: the current "
            "forecast run (mean and 90 % interval)."
        ),
        extra_targets=[OBSERVED_SQL],
    )

    row_verify = build_row_panel(
        ID_ROW_VERIFY,
        "Forecast vs. Observed — 2021-2025 Test Record (not loaded yet)",
        18,
    )
    verify_note = build_text_panel(ID_VERIFY_NOTE, VERIFY_NOTE_HTML, y=19, h=5)
    verify_chart = build_series_panel(
        ID_VERIFY_CHART,
        "Forecast vs. Observed at Lead Day ${verify_lead} — 2021-2025",
        VERIFY_CHART_SQL,
        {"h": 11, "w": 24, "x": 0, "y": 24},
        build_band_overrides("Ensemble mean (as issued)",
                             with_observed=True,
                             observed_label="Observed daily mean flow",
                             show_points=False),
        axis_label="Daily mean flow (cfs)",
        description=(
            "source = 'past_record'. One forecast trajectory per valid date, "
            "taken at the lead day selected above, so overlapping runs are "
            "never plotted as if each day were an independent forecast. "
            "Empty until the 2021-2025 record is loaded."
        ),
        time_from="now-6y",
    )
    verify_table = {
        "datasource": PG_DS,
        "description": ("Mean error of the re-created 2021-2025 forecasts "
                        "against approved USGS daily means, per lead day. "
                        "Empty until source = 'past_record' rows are loaded."),
        "fieldConfig": {
            "defaults": {
                "color": {"mode": "thresholds"},
                "custom": {"align": "auto",
                           "cellOptions": {"type": "auto"},
                           "filterable": False, "inspect": False},
                "mappings": [],
                "thresholds": {"mode": "absolute",
                               "steps": [{"color": "text", "value": None}]},
            },
            "overrides": [
                {"matcher": {"id": "byRegexp", "options": "^(Bias|MAE)$"},
                 "properties": [{"id": "unit", "value": FLOW_UNIT},
                                {"id": "decimals", "value": 1}]},
                {"matcher": {"id": "byName",
                             "options": "MAE (% of observed)"},
                 "properties": [{"id": "unit", "value": "percent"},
                                {"id": "decimals", "value": 1}]},
            ],
        },
        "gridPos": {"h": 8, "w": 24, "x": 0, "y": 35},
        "id": ID_VERIFY_TABLE,
        "options": {"cellHeight": "sm",
                    "footer": {"countRows": False, "fields": "",
                               "reducer": ["sum"], "show": False},
                    "showHeader": True},
        "targets": [{
            "datasource": PG_DS,
            "editorMode": "code",
            "format": "table",
            "rawQuery": True,
            "rawSql": VERIFY_TABLE_SQL,
            "refId": "A",
        }],
        "title": "Accuracy by Lead Day — 2021-2025 Test Record",
        "type": "table",
    }
    return [row_live, live_note, live_chart,
            row_verify, verify_note, verify_chart, verify_table]


def main() -> None:
    # No top tile row.  The provenance the tiles used to show (run date,
    # generated_utc, anchor day, snow-map age) is in the header sentence driven
    # by ${model_inputs}, and staleness — the only value that was not — is part
    # of that sentence too.

    # ---- Forecast section -------------------------------------------------
    # Layout follows the sales mockup (2026-12-03): the chart takes 18/24 and
    # the "Reading the Forecast / Forecast Methodology" panel sits beside it at
    # 6/24, instead of the old full-width caveat block underneath.  Putting the
    # explanation next to the chart means a reader never has to scroll past the
    # graph to find out what the band is.
    title = build_title_panel()
    title["gridPos"] = {"h": 4, "w": 24, "x": 0, "y": 0}

    banner_forecast = build_section_banner(ID_BANNER_FORECAST, SECTION_FORECAST, 4)

    main_chart = build_series_panel(
        ID_MAIN_CHART,
        "River Flow Forecast — ${gauge:text}",
        MAIN_SQL,
        {"h": 14, "w": 18, "x": 0, "y": 6},
        build_band_overrides("Ensemble Mean Flow"),
        axis_label="Daily mean river flow (cfs)",
        description=(
            "Ensemble mean (1,000 members) with the 90% prediction interval "
            "(5th-95th percentile) for the newest run of the selected gauge. "
            "Each point is one local day; lead day 0 is the run date. The "
            "interval can be uneven and the mean can sit outside it — that is "
            "the ensemble, not a plotting error. Forecast only — no measured "
            "flow is plotted. Live forecasts are new and have not yet been "
            "scored against observations. All dates and times are local."
        ),
    )

    # Two boxes stacked on the right of the chart, each sized to its own copy
    # (the first pass gave them the chart's full 14 rows, which left most of
    # each box empty).  One empty row between them separates the two ideas.
    reading = build_text_panel(ID_CAVEAT, READING_HTML, y=6, h=5)
    reading["gridPos"] = {"h": 5, "w": 6, "x": 18, "y": 6}

    methodology = build_text_panel(ID_METHODOLOGY, METHODOLOGY_HTML, y=12, h=6)
    methodology["gridPos"] = {"h": 6, "w": 6, "x": 18, "y": 12}

    # Heading + caption above each probability chart, then the chart itself
    # without a title (Grafana titles cannot take a second line).
    prob_high_caption = build_caption(
        13, PROB_HIGH_TITLE, PROB_HIGH_CAPTION,
        {"h": 2, "w": 12, "x": 0, "y": 20})
    prob_high = build_probability_panel(
        ID_PROB_HIGH, "", PROB_HIGH_SQL,
        {"h": 9, "w": 12, "x": 0, "y": 22},
        prob_field="prob_above_p90",
        clim_field="clim_p90_cfs",
        description=PROB_HIGH_DESC,
    )
    prob_low_caption = build_caption(
        14, PROB_LOW_TITLE, PROB_LOW_CAPTION,
        {"h": 2, "w": 12, "x": 12, "y": 20})
    prob_low = build_probability_panel(
        ID_PROB_LOW, "", PROB_LOW_SQL,
        {"h": 9, "w": 12, "x": 12, "y": 22},
        prob_field="prob_below_p10",
        clim_field="clim_p10_cfs",
        description=PROB_LOW_DESC,
    )

    data_table = build_data_table(y=31)

    # ---- All-gauges overview ---------------------------------------------
    # Each gauge keeps its own y-axis: they differ by more than an order of
    # magnitude (Pine Creek ~50 cfs, Boise ~500 cfs), so one shared axis would
    # flatten the small basins into a line on the floor.  Two rows of two, as
    # in the mockup — 12 units wide each, so the shapes are legible.
    banner_gauges = build_section_banner(ID_BANNER_GAUGES, SECTION_GAUGES, 40)
    overview = []
    for index, (gauge, slug, short, locname) in enumerate(GAUGES):
        row, col = divmod(index, 2)
        overview.append(build_series_panel(
            ID_OVERVIEW_BASE + index,
            short,
            series_sql(f"'{gauge}'"),
            {"h": 10, "w": 12, "x": 12 * col, "y": 42 + 10 * row},
            build_band_overrides("Ensemble Mean Flow", show_points=False),
            axis_label="cfs",
            description=f"{locname} ({gauge}) — site_slug {slug}. Own y-axis: "
                        "flow scales are not comparable across these gauges.",
            show_legend=False,
        ))

    # ---------------------------------------------------------------- panels
    # The customer dashboard stops at the overview: everything below draws
    # measured flow and belongs on the internal verification dashboard.
    panels = (
        [title, banner_forecast, main_chart, reading, methodology,
         prob_high_caption, prob_high, prob_low_caption, prob_low, data_table,
         banner_gauges]
        + overview
    )

    dashboard = {
        "annotations": build_annotations(),
        "description": (
            "Daily ensemble river-flow forecasts (cfs) for four western-US "
            "USGS gauges, 15-day horizon. Mean with the 90 % interval, the "
            "chance of unusually high/low flow for the date relative to each "
            "gauge's own climatology, and per-gauge run freshness. Customer-"
            "facing dashboard; forecast only, no observation data."
        ),
        "editable": False,
        "fiscalYearStartMonth": 0,
        "graphTooltip": 1,
        "id": None,
        "links": [],
        "panels": panels,
        "refresh": "5m",
        "schemaVersion": 39,
        "tags": ["customer", "river", "river flow", "cfs"],
        "templating": build_selection_vars(),
        "time": {"from": TIME_FROM, "to": TIME_TO},
        "timepicker": {},
        "timezone": LOCAL_TZ,
        "title": TITLE,
        "uid": UID,
        "version": 1,
        "weekStart": "",
    }

    # ------------------------------------------------- internal verification
    internal_panels = build_verification_panels()

    internal = {
        "annotations": {
            "list": [{
                "builtIn": 1,
                "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                "enable": True,
                "hide": True,
                "iconColor": "rgba(0, 211, 255, 1)",
                "name": "Annotations & Alerts",
                "type": "dashboard",
            }],
        },
        "description": (
            "INTERNAL. Forecast vs. observed river flow for the four "
            "grp_river gauges, over the 2021-2025 test record "
            "(source = 'past_record', not loaded yet). This is the only river "
            "dashboard that draws measured flow; the customer dashboard "
            "river_flow-grp_river is forecast only."
        ),
        "editable": False,
        "fiscalYearStartMonth": 0,
        "graphTooltip": 1,
        "id": None,
        "links": [],
        "panels": internal_panels,
        "refresh": "",
        "schemaVersion": 39,
        "tags": ["internal", "river", "verification"],
        "templating": build_selection_vars(with_verify_lead=True),
        # The dashboard opens on the LIVE view (30 days of observed history
        # running into the current forecast).  The 2021-2025 verification chart
        # carries its own panel-level override (now-6y) so it is unaffected.
        "time": {"from": "now-31d", "to": "now+14d"},
        "timepicker": {},
        "timezone": LOCAL_TZ,
        "title": TITLE_INTERNAL,
        "uid": UID_INTERNAL,
        "version": 1,
        "weekStart": "",
    }

    for path, payload in ((OUT, dashboard), (OUT_INTERNAL, internal)):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=True)
            fh.write("\n")
        print(f"wrote {path} ({len(payload['panels'])} panels)")


if __name__ == "__main__":
    main()
