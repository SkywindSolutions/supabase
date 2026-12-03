#!/usr/bin/env python3
"""
Load observed USGS daily mean flow into public.river_observed.

WHY THIS EXISTS
---------------
The model author wants the observed history plotted next to the forecast band
("I have absolutely no idea if that looks good or bad").  That history is
``det["observed_last_30_days"]`` from runDiffy — a ``{date: cfs}`` dict covering
the D-30..D-1 window each run is conditioned on.  It does not overlap the
forecast days, so it cannot live on ``river_forecast``; it has its own table.

TWO WAYS IN
-----------
  1. ``--source usgs`` (default) — download it from USGS NWIS directly.  Same
     numbers runDiffy received, because runDiffy received them from the same
     place.  Useful as a bootstrap and as a cross-check: if the model's own
     values disagree with USGS for a date, one of the two downloads is wrong.

  2. ``--source model`` — consume the model's own dict so the pipeline is the
     single writer.  Input JSON either
         {"USGS-13235000": {"2026-12-01": 400.4, "2026-12-02": null}, ...}
     or a single site's ``{date: cfs}`` dict with ``--gauge``.

GAPS ARE DATA
-------------
A day USGS did not publish is stored as a row with ``cfs = NULL``.  That is
deliberately different from a missing row: the dashboard draws a NULL as a gap
in the line, and it must never be drawn as 0.  In winter, ice at these gauges
means the gaps are routine — Pine Creek (USGS-09196500) published nothing for
2026-11-27 .. 2026-11-30 while this was being written.

QUALITY IS PROVISIONAL
----------------------
Recent USGS values are provisional, and winter values are frequently ESTIMATED
from a rating curve through ice.  The USGS qualifier is stored where available;
the dashboard states the caveat regardless, because it cannot tell a good winter
value from a bad one by inspection.

Usage (from supabase/docker/):
    python3 scripts/load_river_observed.py                    # USGS, 45 days
    python3 scripts/load_river_observed.py --days 30 --dry-run
    python3 scripts/load_river_observed.py --source model --model-json det.json
    python3 scripts/load_river_observed.py --backfill-run-status

The writer connects to the ``supabase-db`` container directly as postgres (the
host's 127.0.0.1:5432 is the Supavisor pooler and rejects this user).  The
container IP is resolved with ``docker inspect`` unless ``--db-host`` is given;
the password comes from ``POSTGRES_PASSWORD`` in ``supabase/docker/.env``.
"""
import argparse
import json
import logging
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    import psycopg2
    from psycopg2.extras import execute_values
except ImportError:  # --dry-run still works without a driver
    psycopg2 = None
    execute_values = None

SCRIPT_DIR = Path(__file__).resolve().parent
DOCKER_DIR = SCRIPT_DIR.parent

log = logging.getLogger("load_river_observed")

GID = "grp_river"
LOCAL_TZ = "America/Denver"

# gauge -> (site_slug, locname).  The USGS site id is the gauge with the
# "USGS-" prefix removed.
GAUGES = {
    "USGS-13235000": ("sf_payette_lowman",
                      "SOUTH FORK PAYETTE RIVER AT LOWMAN, ID"),
    "USGS-13185000": ("boise_twin_springs",
                      "BOISE RIVER NR TWIN SPRINGS ID"),
    "USGS-13010065": ("snake_flagg_ranch",
                      "SNAKE RIVER AB JACKSON LAKE AT FLAGG RANCH WY"),
    "USGS-09196500": ("pine_creek_fremont",
                      "PINE CREEK ABOVE FREMONT LAKE, WY"),
}

USGS_DV_URL = "https://waterservices.usgs.gov/nwis/dv/"
PARAM_DISCHARGE_CFS = "00060"  # Discharge, cubic feet per second

UPSERT_SQL = """
    INSERT INTO public.river_observed
        (group_id, gauge, site_slug, locname, obs_date, cfs, quality,
         last_run_date)
    VALUES %s
    ON CONFLICT (gauge, obs_date) DO UPDATE SET
        cfs           = EXCLUDED.cfs,
        quality       = EXCLUDED.quality,
        site_slug     = EXCLUDED.site_slug,
        locname       = EXCLUDED.locname,
        last_run_date = EXCLUDED.last_run_date,
        fetched_utc   = now()
"""

# usgs_age_days = days between the newest USGS value the run could see and the
# run date; degraded above 3 days (the model author's threshold).  Used only to
# populate the columns for rows written before the loader sent them.
BACKFILL_RUN_STATUS_SQL = """
    UPDATE public.river_forecast
       SET usgs_age_days = (forecast_date - anchor_day),
           degraded      = ((forecast_date - anchor_day) > 3)
     WHERE group_id = %s
       AND source = 'live'
       AND anchor_day IS NOT NULL
       AND (usgs_age_days IS DISTINCT FROM (forecast_date - anchor_day)
            OR degraded IS DISTINCT FROM ((forecast_date - anchor_day) > 3))
"""


def _env(key: str) -> str:
    env_path = DOCKER_DIR / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            k, _, v = line.strip().partition("=")
            if k == key:
                return v.strip().strip('"').strip("'")
    return ""


def resolve_db_host(explicit: str | None) -> str:
    if explicit:
        return explicit
    proc = subprocess.run(
        ["docker", "inspect", "-f",
         "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
         "supabase-db"],
        capture_output=True, text=True)
    ip = proc.stdout.strip()
    if not ip:
        log.error("could not resolve the supabase-db container IP; "
                  "pass --db-host")
        sys.exit(2)
    return ip


def local_today() -> date:
    """Today in the model's local day (America/Denver), not UTC.

    The model's days are local standard days; using UTC here would ask for a
    day that has not finished locally yet.
    """
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(LOCAL_TZ)).date()
    except Exception:  # pragma: no cover - tzdata missing
        return datetime.now(timezone.utc).date()


def quality_from_qualifiers(quals: list[str]) -> str | None:
    """Map USGS qualifier codes to one readable string.

    P = provisional, A = approved, e = estimated, Ice = ice-affected.
    Order is preserved so "provisional;ESTIMATED" keeps its meaning.
    """
    if not quals:
        return None
    mapped = []
    for q in quals:
        q = (q or "").strip()
        if not q:
            continue
        low = q.lower()
        if low == "p":
            mapped.append("provisional")
        elif low == "a":
            mapped.append("approved")
        elif low == "e":
            mapped.append("ESTIMATED")
        elif low == "ice":
            mapped.append("ICE")
        else:
            mapped.append(q.upper())
    return ";".join(mapped) or None


def fetch_usgs(gauge: str, start: date, end: date) -> dict[date, tuple]:
    """Return {obs_date: (cfs or None, quality or None)} for one gauge.

    Dates USGS does not return are filled with (None, None) by the caller, so
    a gap becomes an explicit NULL row rather than an absent one.
    """
    site = gauge.split("-", 1)[1]
    query = urllib.parse.urlencode({
        "format": "json",
        "sites": site,
        "parameterCd": PARAM_DISCHARGE_CFS,
        "startDT": start.isoformat(),
        "endDT": end.isoformat(),
        "siteStatus": "all",
    })
    url = f"{USGS_DV_URL}?{query}"
    log.info("%s: GET %s", gauge, url)
    with urllib.request.urlopen(url, timeout=60) as fh:
        payload = json.load(fh)

    series = payload.get("value", {}).get("timeSeries") or []
    if not series:
        log.warning("%s: USGS returned no time series (site may be offline or "
                    "the parameter retired) — every day becomes a NULL row", gauge)
        return {}

    out: dict[date, tuple] = {}
    for ts in series:
        for block in ts.get("values", []):
            for row in block.get("value", []):
                raw = row.get("value")
                # USGS uses a literal "-999999" for no-data in some feeds.
                cfs = None
                if raw not in (None, "", "-999999"):
                    try:
                        cfs = float(raw)
                    except ValueError:
                        cfs = None
                stamp = row.get("dateTime", "")[:10]
                if not stamp:
                    continue
                day = date.fromisoformat(stamp)
                # Keep the richest value if a site returns several methods.
                prev = out.get(day)
                if prev is None or (prev[0] is None and cfs is not None):
                    out[day] = (cfs, quality_from_qualifiers(
                        row.get("qualifiers")
                        or ([row["qualifier"]] if row.get("qualifier") else [])
                    ))
    return out


def load_from_model_json(path: Path, gauge: str | None) -> dict[str, dict]:
    """Normalise the model's ``observed_last_30_days`` into {gauge: {date: cfs}}.

    Accepts either a per-gauge mapping or a single site's flat dict (with
    ``--gauge``).  Values may be null; those stay as gaps.
    """
    raw = json.loads(path.read_text())
    if gauge:
        return {gauge: raw}
    parsed: dict[str, dict] = {}
    for key, value in raw.items():
        if key not in GAUGES:
            log.warning("ignoring unknown gauge key %r in %s", key, path)
            continue
        parsed[key] = value
    if not parsed:
        log.error("%s has no recognised gauge keys (%s)",
                  path, ", ".join(GAUGES))
        sys.exit(2)
    return parsed


def rows_for(gauge: str, values: dict, start: date, end: date,
             last_run: date | None, only_present: bool = False
             ) -> list[tuple]:
    """Build rows for [start, end], NULL where USGS published nothing.

    `only_present=True` writes ONLY the dates the caller actually supplied and
    never invents a NULL for a date it was not told about.  That matters for
    ``--source model``: a partial or truncated dict must not be able to blank
    out good history, because a NULL row overwrites an existing value.
    """
    slug, locname = GAUGES[gauge]
    by_day = {}
    for key, val in values.items():
        try:
            by_day[date.fromisoformat(str(key)[:10])] = val
        except ValueError:
            log.warning("%s: skipping unparsable date %r", gauge, key)

    if only_present:
        days = sorted(d for d in by_day if start <= d <= end)
    else:
        days = []
        day = start
        while day <= end:
            days.append(day)
            day += timedelta(days=1)

    rows = []
    for day in days:
        entry = by_day.get(day)
        cfs = None
        quality = None
        if isinstance(entry, tuple):          # from fetch_usgs
            cfs, quality = entry
        elif isinstance(entry, (int, float)):  # from the model's dict
            cfs = float(entry)
        elif isinstance(entry, str) and entry.strip():
            try:
                cfs = float(entry)
            except ValueError:
                cfs = None
        rows.append((GID, gauge, slug, locname, day, cfs, quality, last_run))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("usgs", "model"), default="usgs")
    parser.add_argument("--days", type=int, default=45,
                        help="how many days of history to fetch (default 45, "
                             "the model's input window)")
    parser.add_argument("--model-json", type=Path,
                        help="{gauge: {date: cfs}} produced by runDiffy")
    parser.add_argument("--gauge", choices=sorted(GAUGES),
                        help="only this gauge (required for a flat model dict)")
    parser.add_argument("--run-date",
                        help="forecast_date of the run that supplied these "
                             "values (default: none; USGS runs leave it NULL)")
    parser.add_argument("--backfill-run-status", action="store_true",
                        help="populate river_forecast.usgs_age_days/degraded "
                             "from anchor_day for existing live rows, then exit")
    parser.add_argument("--db-host")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s  %(message)s")

    gauges = [args.gauge] if args.gauge else sorted(GAUGES)
    last_run = date.fromisoformat(args.run_date) if args.run_date else None

    if args.backfill_run_status:
        if args.dry_run:
            log.info("would run:\n%s" % BACKFILL_RUN_STATUS_SQL.strip())
            return 0
        host = resolve_db_host(args.db_host)
        conn = psycopg2.connect(host=host, port=5432, dbname="postgres",
                                user="postgres",
                                password=_env("POSTGRES_PASSWORD"))
        with conn, conn.cursor() as cur:
            cur.execute(BACKFILL_RUN_STATUS_SQL, (GID,))
            log.info("backfilled run status for %d row(s)", cur.rowcount)
        conn.close()
        return 0

    end = local_today() - timedelta(days=1)   # a daily mean needs a full day
    start = end - timedelta(days=args.days - 1)

    if args.source == "model":
        if not args.model_json:
            log.error("--source model needs --model-json")
            return 2
        per_gauge = load_from_model_json(args.model_json, args.gauge)
        # Only touch the gauges the caller actually supplied.  Inventing the
        # other three would write 45 NULLs each over real history.
        gauges = sorted(per_gauge)
        log.info("model source: %d gauge(s) in the input: %s",
                 len(gauges), ", ".join(gauges))
    else:
        per_gauge = {g: fetch_usgs(g, start, end) for g in gauges}

    all_rows = []
    for gauge in gauges:
        values = per_gauge.get(gauge, {})
        rows = rows_for(gauge, values, start, end, last_run,
                        only_present=(args.source == "model"))
        published = sum(1 for r in rows if r[5] is not None)
        log.info("%s: %d day(s) in window, %d published, %d gap(s)",
                 gauge, len(rows), published, len(rows) - published)
        all_rows.extend(rows)

    if args.dry_run:
        for row in all_rows[:5] + all_rows[-3:]:
            log.info("dry-run row: %s", row)
        log.info("dry-run: %d row(s) would be upserted", len(all_rows))
        return 0

    if not all_rows:
        log.error("nothing to load")
        return 1

    host = resolve_db_host(args.db_host)
    conn = psycopg2.connect(host=host, port=5432, dbname="postgres",
                            user="postgres",
                            password=_env("POSTGRES_PASSWORD"))
    with conn, conn.cursor() as cur:
        execute_values(cur, UPSERT_SQL, all_rows, page_size=500)
    conn.close()
    log.info("upserted %d row(s) into public.river_observed", len(all_rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
