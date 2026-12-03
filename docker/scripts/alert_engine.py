#!/usr/bin/env python3
"""Evaluate forecast-condition alert rules and send email digests.

Pairs with the `alert_rules` / `alert_contacts` / `alert_state` tables from
`db/migrations/20261124000001_email_alert_rules.sql`.

Semantics (deliberately boring, so customers trust it)
------------------------------------------------------
* A rule is "firing" for a location when **any** forecast hour inside the lead
  window satisfies the comparator+threshold. For the Charleston rule that is
  "some hour in the next 6 h has probvis15 >= 0.50".
* Email is sent **once per transition into firing** (`ok`/`no_data` -> `firing`).
  A condition that stays true for hours is *not* re-mailed every cycle, and a
  rolling window that slides forward is not treated as a new event.
* `cooldown_minutes` guards the remaining case: a forecast that flaps between
  firing and ok. Re-fires inside the cooldown are recorded as `suppressed`.
* Multiple locations breach -> **one digest email**, not one per location.
* `no_data` (no forecast rows for the metric) never sends a threshold email; it
  is recorded so an ingestion outage cannot masquerade as calm conditions.

Usage
-----
    python3 alert_engine.py --dry-run          # evaluate, print what would be sent
    python3 alert_engine.py                    # evaluate and deliver
    python3 alert_engine.py --test             # send a preview email regardless of state
    python3 alert_engine.py --force --rule 1   # ignore state + cooldown (careful)
    python3 alert_engine.py --list             # show rules and current state

Environment: POSTGRES_* (see alert_service.py) plus the mailer's ALERT_EMAIL_* /
SENDGRID_* variables.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

try:  # Reason: the pure evaluation/rendering logic is unit-tested without a driver.
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore[assignment]

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mailer  # noqa: E402

log = logging.getLogger("alert_engine")

# Reason: `metric` becomes an SQL identifier, so it must never come from user
# input unvalidated. This is the complete allow-list of evaluable columns.
# The label is the *quantity*, not the sentence: describe_rule() adds the
# "50% or greater probability of ..." framing, so it must not be duplicated here.
ALLOWED_METRICS = {
    "probvis15": ("visibility", "visibility below 1.5 nmi"),
    "probvis1": ("visibility", "visibility below 1 nmi"),
    "probvis075": ("visibility", "visibility below 0.75 nmi"),
    "probvis05": ("visibility", "visibility below 0.5 nmi"),
    "vismean": ("visibility", "forecast visibility"),
    "tidemean": ("tide", "forecast tide height"),
    "windspdmean": ("wind", "forecast wind speed"),
}

# Fallback when neither the rule nor default_models.json names a model.
DEFAULT_MODEL_BY_PRODUCT = {
    "visibility": "fog_1",
    "tide": "tide_astro",
    "wind": "wind_nbm",
}

PROBABILITY_METRICS = {"probvis15", "probvis1", "probvis075", "probvis05"}

DEFAULT_MODELS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "default_models.json")


def load_env_file(path: str | None = None) -> None:
    """Populate os.environ from docker/.env without overriding real env vars.

    Reason: `source .env` in a shell breaks on unquoted values containing spaces
    (e.g. ALERT_SMTP_FROM_NAME=Skywind Forecast Alerts), so the file is parsed
    instead. Absent file is not an error — inside the container the values arrive
    as real environment variables.
    """
    if path is None:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    try:
        with open(path) as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


def get_db() -> psycopg.Connection:
    if psycopg is None:
        raise RuntimeError("psycopg is not installed; evaluation requires the DB driver")
    return psycopg.connect(
        host=os.environ.get("POSTGRES_HOST", "supabase-db"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        dbname=os.environ.get("POSTGRES_DB", "postgres"),
        user=os.environ.get("POSTGRES_USER", "postgres"),
        password=os.environ.get("POSTGRES_PASSWORD", ""),
    )


def db_rows(conn: psycopg.Connection, sql: str, params: tuple | None = None) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        if cur.description is None:
            return []
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def db_exec(conn: psycopg.Connection, sql: str, params: tuple | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(sql, params)
    conn.commit()


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def resolve_model(group_id: str, product: str, rule_model: str | None) -> str:
    """Rule override -> default_models.json -> product fallback."""
    if rule_model:
        return rule_model
    try:
        with open(DEFAULT_MODELS_PATH) as fh:
            data = json.load(fh)
        value = (data.get("groups", {}).get(group_id) or {}).get(product)
        if isinstance(value, str) and value:
            return value
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("default_models.json unreadable (%s); using fallback model", exc)
    return DEFAULT_MODEL_BY_PRODUCT.get(product, "fog_1")


def load_rules(conn: psycopg.Connection, rule_id: int | None = None) -> list[dict]:
    sql = """
        SELECT r.*, c.email, c.display_name AS contact_name, c.is_active AS contact_active,
               c.bounce_state
        FROM public.alert_rules r
        JOIN public.alert_contacts c ON c.id = r.contact_id
        WHERE r.enabled
    """
    params: tuple = ()
    if rule_id is not None:
        sql += " AND r.id = %s"
        params = (rule_id,)
    sql += " ORDER BY r.id"
    return db_rows(conn, sql, params or None)


def target_locids(conn: psycopg.Connection, group_id: str, model: str,
                  metric: str, rule_locid: str | None) -> list[str]:
    """Locations this rule covers: the rule's own locid, or the group's locations."""
    if rule_locid:
        return [rule_locid]
    rows = db_rows(conn, """
        SELECT DISTINCT locid FROM public.forecast_locations WHERE group_id = %s
        ORDER BY locid
    """, (group_id,))
    locids = [r["locid"] for r in rows]
    if locids:
        return locids
    # Reason: a group may have forecast rows but no registry entry yet.
    rows = db_rows(conn, f"""
        SELECT DISTINCT locid FROM public.forecast_data
        WHERE group_id = %s AND model = %s AND {metric} IS NOT NULL
          AND "timestamp" >= NOW()
        ORDER BY locid
    """, (group_id, model))
    return [r["locid"] for r in rows]


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def fetch_window(conn: psycopg.Connection, group_id: str, model: str, locid: str,
                 metric: str, lead_hours: int) -> tuple[list[dict], Any]:
    """Forecast rows for the newest run, inside the lead window.

    Returns (rows, startdt). Resolving the newest run first keeps this on the
    existing run-lookup indexes; it never aggregates across history.
    """
    if metric not in ALLOWED_METRICS:
        raise ValueError(f"metric not allowed: {metric!r}")

    run = db_rows(conn, f"""
        SELECT startdt FROM public.forecast_data
        WHERE group_id = %s AND locid = %s AND model = %s
          AND {metric} IS NOT NULL AND startdt <= NOW()
        ORDER BY startdt DESC
        LIMIT 1
    """, (group_id, locid, model))
    if not run:
        return [], None
    startdt = run[0]["startdt"]

    rows = db_rows(conn, f"""
        SELECT "timestamp" AS ts, {metric} AS value
        FROM public.forecast_data
        WHERE group_id = %s AND locid = %s AND model = %s AND startdt = %s
          AND {metric} IS NOT NULL
          AND "timestamp" >= NOW()
          AND "timestamp" <= NOW() + (%s || ' hours')::interval
        ORDER BY "timestamp"
    """, (group_id, locid, model, startdt, lead_hours))
    return rows, startdt


def breaches(rows: Sequence[dict], comparator: str, threshold: float) -> list[dict]:
    out = []
    for row in rows:
        value = float(row["value"])
        if (comparator == "above" and value >= threshold) or \
           (comparator == "below" and value <= threshold):
            out.append(row)
    return out


def peak_value(rows: Iterable[dict], comparator: str) -> float | None:
    values = [float(r["value"]) for r in rows]
    if not values:
        return None
    return max(values) if comparator == "above" else min(values)


def fingerprint(startdt: Any, breach_rows: Sequence[dict]) -> str:
    """Stable identity for 'this breach set from this model run'.

    Buckets to the hour: the rolling window slides every cycle, so including raw
    timestamps would look like a new event each time.
    """
    hours = sorted({r["ts"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H") for r in breach_rows})
    basis = f"{startdt}|{'|'.join(hours)}"
    return hashlib.sha1(basis.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def describe_rule(rule: dict) -> str:
    """Human phrase for the condition, e.g. '50% or greater probability of ...'."""
    metric = rule["metric"]
    _, label = ALLOWED_METRICS.get(metric, (rule["product"], metric))
    threshold = float(rule["threshold_value"])
    direction = "at or above" if rule["comparator"] == "above" else "at or below"
    if metric in PROBABILITY_METRICS:
        return f"{threshold * 100:.0f}% or greater probability of {label}"
    unit = "kt" if rule["product"] == "wind" else ("ft" if rule["product"] == "tide" else "nmi")
    return f"{label} {direction} {threshold:g} {unit}"


def format_local(ts: datetime, tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except Exception:  # noqa: BLE001 - invalid tz must not break sending
        tz = timezone.utc
    local = ts.astimezone(tz)
    return local.strftime("%a %d %b %H:%M %Z")


def render(rule: dict, group_name: str, findings: list[dict],
           test: bool = False) -> tuple[str, str, str]:
    """Build (subject, text_body, html_body) for the digest.

    Deliberately does not name the forecast model or run time: customers read
    this as an operational alert, and internal provenance belongs in the logs and
    `alert_events`, not in the message body.
    """
    tz_name = rule.get("timezone") or "America/New_York"
    window = int(rule["lead_window_hours"])
    condition = describe_rule(rule)
    subject = f"Low visibility risk — {group_name} (next {window} hours)"
    if findings:
        worst = max(f["peak"] for f in findings)
        subject = (f"{len(findings)} location{'s' if len(findings) > 1 else ''} at risk — "
                   f"visibility below 1.5 nmi ({worst * 100:.0f}%)")
    # Reason: prefix last — the findings branch above rewrites the subject, so an
    # earlier prefix would be discarded.
    if test:
        subject = "[TEST] " + subject

    lines = [
        f"{condition} in the next {window} hours.",
        "",
    ]
    for f in findings:
        lines.append(f"  {f['locname']}")
        lines.append(f"    first at risk : {format_local(f['first_breach'], tz_name)}")
        lines.append(f"    peak chance   : {f['peak'] * 100:.0f}%")
        lines.append("")
    if not findings:
        lines.append("  No location currently meets this threshold.")
        lines.append("")
    lines += [
        f"Evaluated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        "",
        "You receive this because you subscribed to forecast alerts for this",
        "location group. Reply to this email to reach the forecast team.",
    ]
    if test:
        lines.insert(0, "*** TEST MESSAGE — not a live alert ***")
        lines.insert(1, "")

    rows_html = "".join(
        "<tr>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #eee'>{html.escape(f['locname'])}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #eee'>{html.escape(format_local(f['first_breach'], tz_name))}</td>"
        f"<td style='padding:6px 8px;border-bottom:1px solid #eee;text-align:right'><b>{f['peak'] * 100:.0f}%</b></td>"
        "</tr>"
        for f in findings
    ) or "<tr><td colspan='3' style='padding:6px 8px;color:#666'>No location currently meets this threshold.</td></tr>"

    note = ("<p style='background:#fff4e5;border:1px solid #ffd8a8;padding:8px 10px;'>"
            "<b>TEST MESSAGE</b> — not a live alert.</p>" if test else "")

    html_body = f"""<html><body style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:600px;margin:24px auto;color:#222">
{note}
<h2 style="font-size:18px;margin:0 0 4px">Low visibility risk — {html.escape(group_name)}</h2>
<p style="color:#555;margin:0 0 16px">{html.escape(condition)} in the next {window} hours.</p>
<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;font-size:14px">
<tr style="text-align:left;color:#666">
  <th style="padding:6px 8px;border-bottom:1px solid #ddd">Location</th>
  <th style="padding:6px 8px;border-bottom:1px solid #ddd">First at risk</th>
  <th style="padding:6px 8px;border-bottom:1px solid #ddd;text-align:right">Peak chance</th>
</tr>
{rows_html}
</table>
<p style="font-size:12px;color:#777;margin-top:18px">
You receive this because you subscribed to forecast alerts for this location group.
</p>
</body></html>"""

    return subject, "\n".join(lines), html_body


# ---------------------------------------------------------------------------
# Cycle
# ---------------------------------------------------------------------------


def run_cycle(dry_run: bool = False, force: bool = False, rule_id: int | None = None,
              test: bool = False) -> dict:
    """Evaluate all enabled rules once. Returns a summary dict."""
    summary: dict[str, Any] = {"rules": 0, "notified": 0, "suppressed": 0, "errors": 0}
    conn = get_db()
    try:
        rules = load_rules(conn, rule_id)
    except Exception as exc:  # noqa: BLE001
        log.error("Cannot load rules: %s", exc)
        conn.close()
        summary["errors"] += 1
        return summary

    for rule in rules:
        summary["rules"] += 1
        try:
            _evaluate_rule(conn, rule, summary, dry_run=dry_run, force=force, test=test)
        except Exception as exc:  # noqa: BLE001 - one bad rule must not stop the rest
            summary["errors"] += 1
            log.exception("Rule %s failed: %s", rule.get("id"), exc)
    conn.close()
    return summary


def _evaluate_rule(conn: psycopg.Connection, rule: dict, summary: dict, *,
                   dry_run: bool, force: bool, test: bool) -> None:
    group_id = rule["group_id"]
    metric = rule["metric"]
    model = resolve_model(group_id, rule["product"], rule.get("model"))
    locids = target_locids(conn, group_id, model, metric, rule.get("locid"))

    group = db_rows(conn, "SELECT display_name FROM public.customer_groups WHERE group_id = %s",
                    (group_id,))
    group_name = group[0]["display_name"] if group else group_id

    existing = {r["locid"]: r for r in db_rows(
        conn, "SELECT * FROM public.alert_state WHERE rule_id = %s", (rule["id"],))}

    findings: list[dict] = []
    transitions: list[str] = []
    startdt_seen = None

    for locid in locids:
        rows, startdt = fetch_window(conn, group_id, model, locid, metric,
                                     int(rule["lead_window_hours"]))
        startdt_seen = startdt_seen or startdt
        locname = db_rows(conn, """
            SELECT locname FROM public.forecast_locations
            WHERE group_id = %s AND locid = %s
        """, (group_id, locid))
        locname = (locname[0]["locname"] if locname else None) or locid

        if not rows:
            _set_state(conn, rule["id"], locid, "no_data", None, None, None, dry_run)
            continue

        hit = breaches(rows, rule["comparator"], float(rule["threshold_value"]))
        prev = (existing.get(locid) or {}).get("state", "ok")

        if hit:
            fp = fingerprint(startdt, hit)
            peak = peak_value(hit, rule["comparator"]) or 0.0
            findings.append({
                "locid": locid, "locname": locname,
                "first_breach": hit[0]["ts"], "peak": peak, "fingerprint": fp,
            })
            if prev != "firing":
                transitions.append(locid)
            _set_state(conn, rule["id"], locid, "firing", fp, hit[0]["ts"], peak, dry_run)
        else:
            _set_state(conn, rule["id"], locid, "ok", None, None,
                       peak_value(rows, rule["comparator"]), dry_run)

    should_send = bool(findings) and (bool(transitions) or force or test)
    if findings and not transitions and not force and not test:
        log.info("Rule %s still firing for %d location(s); not re-sending",
                 rule["id"], len(findings))

    if not should_send:
        if findings:
            _log_event(conn, rule, "suppressed",
                       {"reason": "no transition", "locations": [f["locid"] for f in findings]},
                       dry_run)
            summary["suppressed"] += 1
        return

    last = max((s.get("last_notified_at") for s in existing.values()
                if s.get("last_notified_at")), default=None)
    cooldown = int(rule.get("cooldown_minutes") or 0)
    if last and not force and not test:
        age_min = (datetime.now(timezone.utc) - last).total_seconds() / 60
        if age_min < cooldown:
            log.info("Rule %s within cooldown (%.0f < %d min); suppressing",
                     rule["id"], age_min, cooldown)
            _log_event(conn, rule, "suppressed",
                       {"reason": "cooldown", "minutes_since": round(age_min)}, dry_run)
            summary["suppressed"] += 1
            return

    subject, text_body, html_body = render(rule, group_name, findings, test=test)
    if dry_run:
        print("\n" + "=" * 78)
        print(f"[dry-run] rule {rule['id']} -> {rule['email']}")
        print(f"Subject: {subject}")
        print("-" * 78)
        print(text_body)
        print("=" * 78)
        summary["notified"] += 1
        return

    ok, detail = mailer.deliver(rule["email"], subject, text_body, html_body,
                                categories=["forecast-alert", group_id])
    if ok:
        summary["notified"] += 1
        now = datetime.now(timezone.utc)
        for f in findings:
            db_exec(conn, """
                UPDATE public.alert_state SET last_notified_at = %s, last_payload = %s
                WHERE rule_id = %s AND locid = %s
            """, (now, json.dumps({"subject": subject, "peak": f["peak"]},
                                  default=str), rule["id"], f["locid"]))
        _log_event(conn, rule, "sent", {"subject": subject, "locations": [f["locid"] for f in findings],
                                        "detail": detail}, dry_run)
    else:
        summary["errors"] += 1
        _log_event(conn, rule, "send_failed", {"error": detail}, dry_run)


def _set_state(conn: psycopg.Connection, rule_id: int, locid: str, state: str,
               fp: str | None, first_breach: Any, peak: float | None,
               dry_run: bool) -> None:
    if dry_run:
        return
    db_exec(conn, """
        INSERT INTO public.alert_state
            (rule_id, locid, state, fingerprint, first_breach_at, peak_value,
             last_state_change_at)
        VALUES (%s, %s, %s, %s, %s, %s, NOW())
        ON CONFLICT (rule_id, locid) DO UPDATE SET
            state = EXCLUDED.state,
            fingerprint = EXCLUDED.fingerprint,
            first_breach_at = EXCLUDED.first_breach_at,
            peak_value = EXCLUDED.peak_value,
            last_state_change_at = CASE
                WHEN public.alert_state.state IS DISTINCT FROM EXCLUDED.state
                THEN NOW() ELSE public.alert_state.last_state_change_at END
    """, (rule_id, locid, state, fp, first_breach, peak))


def _log_event(conn: psycopg.Connection, rule: dict, event_type: str,
               detail: dict, dry_run: bool) -> None:
    if dry_run:
        return
    db_exec(conn, """
        INSERT INTO public.alert_events (rule_id, contact_id, group_id, event_type, detail)
        VALUES (%s, %s, %s, %s, %s)
    """, (rule["id"], rule["contact_id"], rule["group_id"], event_type,
          json.dumps(detail, default=str)))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def list_rules() -> int:
    load_env_file()
    conn = get_db()
    try:
        rules = db_rows(conn, """
            SELECT r.id, r.group_id, r.label, r.metric, r.comparator, r.threshold_value,
                   r.lead_window_hours, r.enabled, c.email
            FROM public.alert_rules r JOIN public.alert_contacts c ON c.id = r.contact_id
            ORDER BY r.id
        """)
        for r in rules:
            states = db_rows(conn, """
                SELECT locid, state, peak_value, first_breach_at, last_notified_at
                FROM public.alert_state WHERE rule_id = %s ORDER BY locid
            """, (r["id"],))
            print(f"\nRule {r['id']}: {r['label']}  [{r['group_id']}]")
            print(f"  {r['metric']} {r['comparator']} {r['threshold_value']} "
                  f"within {r['lead_window_hours']}h -> {r['email']} "
                  f"({'enabled' if r['enabled'] else 'DISABLED'})")
            if not states:
                print("  state: (never evaluated)")
            for s in states:
                peak = f"{s['peak_value'] * 100:.0f}%" if s["peak_value"] is not None else "-"
                print(f"  {s['state']:8} {s['locid']:<10} peak={peak:<6} "
                      f"first={s['first_breach_at']} last_notified={s['last_notified_at']}")
    finally:
        conn.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate forecast alert rules.")
    parser.add_argument("--dry-run", action="store_true",
                        help="evaluate and print, without writing state or sending")
    parser.add_argument("--force", action="store_true",
                        help="ignore transition and cooldown checks (use sparingly)")
    parser.add_argument("--test", action="store_true",
                        help="send a [TEST] preview via the real transport")
    parser.add_argument("--rule", type=int, default=None, help="only this rule id")
    parser.add_argument("--list", action="store_true", help="show rules and state, then exit")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )

    if args.list:
        return list_rules()

    load_env_file()
    summary = run_cycle(dry_run=args.dry_run, force=args.force,
                        rule_id=args.rule, test=args.test)
    print(f"\ncycle: {summary}")
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
