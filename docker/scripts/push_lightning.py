#!/usr/bin/env python3
"""
Push GOES GLM lightning flashes into Supabase for the Port Everglades
dashboard.

Runs the stateful poller from /home/matt/src/glm_lightning (``glm_poll.py``)
every ``--interval`` seconds (default 60).  Each cycle:

  * downloads only GLM files it has not parsed yet (files leave the
    ``lookback_minutes`` window after ~5 minutes);
  * deduplicates flashes seen by GOES-19 and GOES-18;
  * computes each flash's distance to the configured sites and reports a
    flash once per site;
  * this script upserts the new flashes into ``public.lightning_flashes``
    (``flash_uid`` is the primary key, so restarts and late duplicates are
    harmless) and refreshes the one-row ``public.lightning_status`` heartbeat.

The poller is long-running.  It is supervised by a per-minute cron line that
uses ``flock -n`` on a lock file: while the poller is alive the new cron
invocation exits immediately; if it dies, the next minute restarts it.

Usage (from supabase/docker/):
    python3 scripts/push_lightning.py                 # run forever, 60 s cycle
    python3 scripts/push_lightning.py --once          # one cycle (testing)
    python3 scripts/push_lightning.py --dump          # one cycle, print JSON

Environment:
    The GLM package and its dependencies live in the source repo.  On this VM
    netCDF4 is installed into ``glm_lightning/vendor``; the cron line therefore
    sets PYTHONPATH to that directory or this script adds it automatically
    (``--glm-dir``).  boto3/numpy/pyyaml are system packages.

    The writer connects to the ``supabase-db`` container directly as postgres
    (the host's 127.0.0.1:5432 is the Supavisor pooler and rejects this user).
    The container IP is resolved with ``docker inspect`` unless ``--db-host``
    is supplied; the password comes from ``POSTGRES_PASSWORD`` in
    ``supabase/docker/.env``.
"""
import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values

SCRIPT_DIR = Path(__file__).resolve().parent
DOCKER_DIR = SCRIPT_DIR.parent
DEFAULT_CONFIG = SCRIPT_DIR / "lightning_port_everglades.yaml"
DEFAULT_GLM_DIR = Path("/home/matt/src/glm_lightning")

log = logging.getLogger("push_lightning")

INSERT_SQL = """
    INSERT INTO public.lightning_flashes (
        flash_uid, group_id, flash_time, latitude, longitude,
        energy_joules, satellite, quality_flag, flash_area_sq_miles,
        first_reported_for
    ) VALUES %s
    ON CONFLICT (flash_uid) DO NOTHING
"""

STATUS_SQL = """
    INSERT INTO public.lightning_status (
        group_id, last_cycle_at, last_success_at, usable_satellites,
        flashes_in_window, new_flashes, time_coverage_start,
        time_coverage_end, satellite_errors, warnings, updated_at
    ) VALUES (
        %(group_id)s, %(last_cycle_at)s, %(last_success_at)s,
        %(usable_satellites)s, %(flashes_in_window)s, %(new_flashes)s,
        %(time_coverage_start)s, %(time_coverage_end)s,
        %(satellite_errors)s, %(warnings)s, NOW()
    )
    ON CONFLICT (group_id) DO UPDATE SET
        last_cycle_at       = EXCLUDED.last_cycle_at,
        last_success_at     = COALESCE(EXCLUDED.last_success_at,
                                       public.lightning_status.last_success_at),
        usable_satellites   = EXCLUDED.usable_satellites,
        flashes_in_window   = EXCLUDED.flashes_in_window,
        new_flashes         = EXCLUDED.new_flashes,
        time_coverage_start = EXCLUDED.time_coverage_start,
        time_coverage_end   = EXCLUDED.time_coverage_end,
        satellite_errors    = EXCLUDED.satellite_errors,
        warnings            = EXCLUDED.warnings,
        updated_at          = NOW()
"""


def load_env(env_path: Path) -> dict:
    """Read key=value pairs from a .env file without executing it."""
    env: dict[str, str] = {}
    if not env_path.exists():
        return env
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def resolve_db_host(explicit: str | None) -> str:
    """Return the supabase-db container IP (the pooler owns host 5432)."""
    if explicit:
        return explicit
    out = subprocess.run(
        ["docker", "inspect", "-f",
         "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
         "supabase-db"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    if not out:
        raise RuntimeError("could not resolve the supabase-db container IP")
    return out


def connect(args) -> "psycopg2.extensions.connection":
    env = load_env(DOCKER_DIR / ".env")
    password = os.environ.get("POSTGRES_PASSWORD") or env.get("POSTGRES_PASSWORD")
    if not password:
        raise RuntimeError("POSTGRES_PASSWORD not found in environment or .env")
    return psycopg2.connect(
        host=resolve_db_host(args.db_host),
        port=args.db_port,
        user=args.db_user,
        password=password,
        dbname=args.db_name,
        connect_timeout=10,
    )


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _alert_distance(alert: dict) -> float:
    """Mirror glm_lightning._alert_distance for choosing the nearest report."""
    edge = alert.get("edge_distance_miles")
    if edge is not None:
        return float(edge)
    return float(alert.get("distance_miles") or 0.0)


def write_cycle(conn, summary: dict, group_id: str) -> int:
    """Insert the cycle's new flashes and refresh the status row.

    Returns the number of new rows actually stored (duplicates excluded).
    """
    alerts = summary.get("alerts") or []

    # A flash can be reported once per site (late duplicates included).  Keep
    # one row per flash_uid, from the report with the smallest alert distance.
    best: dict[str, tuple[float, dict]] = {}
    for alert in alerts:
        uid = alert.get("flash_uid")
        flash_time = _parse_time(alert.get("time_utc"))
        if not uid or flash_time is None:
            continue
        distance = _alert_distance(alert)
        if uid not in best or distance < best[uid][0]:
            best[uid] = (distance, alert)

    rows = []
    for uid, (_, alert) in best.items():
        rows.append((
            uid,
            group_id,
            _parse_time(alert["time_utc"]),
            alert["latitude"],
            alert["longitude"],
            alert.get("energy_joules"),
            alert.get("satellite"),
            alert.get("quality_flag"),
            alert.get("flash_area_sq_miles"),
            alert.get("location"),
        ))

    usable = summary.get("usable_satellites") or []
    cycle_time = _parse_time(summary.get("cycle_time"))
    params = {
        "group_id": group_id,
        "last_cycle_at": cycle_time,
        "last_success_at": cycle_time if usable else None,
        "usable_satellites": usable,
        "flashes_in_window": summary.get("flashes_in_window"),
        "new_flashes": len(rows),
        "time_coverage_start": _parse_time(summary.get("time_coverage_start")),
        "time_coverage_end": _parse_time(summary.get("time_coverage_end")),
        "satellite_errors": json.dumps(summary.get("satellite_errors") or {}),
        "warnings": json.dumps(summary.get("warnings") or []),
    }

    with conn:
        with conn.cursor() as cur:
            inserted = 0
            if rows:
                execute_values(cur, INSERT_SQL, rows)
                inserted = cur.rowcount
            cur.execute(STATUS_SQL, params)
    return inserted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the GOES GLM poller and write flashes to Supabase.",
    )
    parser.add_argument("-c", "--config", default=str(DEFAULT_CONFIG),
                        help="GLM config YAML (default: %(default)s)")
    parser.add_argument("--glm-dir", default=str(DEFAULT_GLM_DIR),
                        help="Directory containing glm_lightning.py / glm_poll.py "
                             "(default: %(default)s)")
    parser.add_argument("--group-id", default="grp_portEverglades",
                        help="group_id stored on every row (default: %(default)s)")
    parser.add_argument("--interval", type=float, default=60.0,
                        help="Seconds between poll cycles (default: %(default)s)")
    parser.add_argument("--once", action="store_true",
                        help="Run one cycle and exit")
    parser.add_argument("--dump", action="store_true",
                        help="Run one cycle, print the summary JSON, write to DB "
                             "and exit")
    parser.add_argument("--db-host", default=None,
                        help="Postgres host (default: supabase-db container IP)")
    parser.add_argument("--db-port", type=int, default=5432)
    parser.add_argument("--db-user", default="postgres")
    parser.add_argument("--db-name", default="postgres")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # Import the GLM package from its own checkout.  netCDF4 on this VM lives
    # in <glm-dir>/vendor, so make both importable without requiring the cron
    # line to export PYTHONPATH.
    glm_dir = Path(args.glm_dir).resolve()
    for path in (glm_dir / "vendor", glm_dir):
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))

    try:
        import glm_lightning  # noqa: F401  (imported for side-effect/validation)
        from glm_poll import LightningPoller
    except Exception as exc:  # pragma: no cover - startup failure
        log.error("cannot import glm_lightning from %s: %s", glm_dir, exc)
        return 2

    import glm_lightning as glm

    cfg = glm.load_config(args.config)
    log.info("config %s: %d locations, satellites=%s, radius=%.1f mi, "
             "lookback=%s min", args.config, len(cfg["locations"]),
             ",".join(cfg["satellites"]), cfg["radius_miles"],
             cfg.get("lookback_minutes"))

    poller = None
    conn = None
    last_problems: list[str] = []

    while True:
        elapsed_start = time.monotonic()
        try:
            if poller is None:
                poller = LightningPoller(cfg)

            summary = poller.poll_once()

            # Retry the DB write with a fresh connection: the poller has
            # already marked these flashes reported, so dropping the summary
            # on a transient database error would lose them.
            inserted = None
            for attempt in range(1, 4):
                try:
                    if conn is None:
                        conn = connect(args)
                    inserted = write_cycle(conn, summary, args.group_id)
                    break
                except psycopg2.Error as exc:
                    log.warning("database write failed (attempt %d/3): %s",
                                attempt, exc)
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    if attempt < 3:
                        time.sleep(5)
            if inserted is None:
                raise RuntimeError("database write failed after 3 attempts")

            usable = ",".join(s.upper() for s in
                              (summary.get("usable_satellites") or [])) or "none"
            print(f"[{summary['cycle_time']}] usable={usable} "
                  f"flashes_in_window={summary.get('flashes_in_window')} "
                  f"new={len(summary.get('alerts') or [])} "
                  f"inserted={inserted}", flush=True)

            if args.dump:
                print(json.dumps(glm._json_safe(summary), allow_nan=False),
                      flush=True)

            problems = [f"{sat.upper()} failed: {err}"
                        for sat, err in
                        (summary.get("satellite_errors") or {}).items()]
            problems += summary.get("warnings") or []
            if problems != last_problems:
                for msg in problems:
                    print(f"  WARNING: {msg}", flush=True)
                last_problems = problems
        except Exception as exc:
            # A failed cycle must not kill the poller: the next cycle retries,
            # and a lost DB connection is re-established on the next attempt.
            log.exception("poll cycle failed: %s", exc)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            if args.once or args.dump:
                return 1

        if args.once or args.dump:
            break

        spent = time.monotonic() - elapsed_start
        time.sleep(max(0.0, args.interval - spent))

    if conn is not None:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
