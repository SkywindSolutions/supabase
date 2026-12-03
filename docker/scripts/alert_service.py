#!/usr/bin/env python3
"""
Skywind SMS Alert Service.

A lightweight HTTP API and background checker that sends SMS alerts when tide
values cross user-configured thresholds.  Designed to run as a Docker sidecar
alongside the Grafana + Supabase stack.

Architecture
------------
- HTTP API (Flask) exposes CRUD endpoints at ``/api/alerts/subscriptions``.
- Authentication: validates requests by forwarding the caller's Grafana session
  cookie to Grafana's ``/api/user`` endpoint, extracting username and org role.
- Background thread polls the ``forecast_data`` table every CHECK_INTERVAL_SECONDS,
  compares current interpolated tide values against active subscriptions, and
  sends SMS via Twilio when a threshold is breached.

Required environment variables
------------------------------
POSTGRES_HOST          PostgreSQL hostname             (default: supabase-db)
POSTGRES_PORT          PostgreSQL port                 (default: 5432)
POSTGRES_DB            PostgreSQL database name        (default: postgres)
POSTGRES_USER          PostgreSQL user                 (default: postgres)
POSTGRES_PASSWORD      PostgreSQL password             (required)
GRAFANA_INTERNAL_URL   Grafana URL reachable from this container (default: http://grafana:3000)
TWILIO_ACCOUNT_SID     Twilio Account SID              (required for SMS)
TWILIO_AUTH_TOKEN      Twilio Auth Token               (required for SMS)
TWILIO_FROM_NUMBER     Twilio phone number (E.164)     (required for SMS)
CHECK_INTERVAL_SECONDS Seconds between threshold checks (default: 300)
LOG_LEVEL              Logging verbosity               (default: INFO)
"""

from __future__ import annotations

import hmac
import html as _html
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dt_time, timezone
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from flask import Flask, Response, jsonify, request, send_from_directory

import mailer
import alert_engine

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

POSTGRES_HOST = os.environ.get("POSTGRES_HOST", "supabase-db")
POSTGRES_PORT = os.environ.get("POSTGRES_PORT", "5432")
POSTGRES_DB = os.environ.get("POSTGRES_DB", "postgres")
POSTGRES_USER = os.environ.get("POSTGRES_USER", "postgres")
POSTGRES_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "")
GRAFANA_INTERNAL_URL = os.environ.get("GRAFANA_INTERNAL_URL", "http://grafana:3000")

TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM_NUMBER = os.environ.get("TWILIO_FROM_NUMBER", "")

CHECK_INTERVAL_SECONDS = int(os.environ.get("CHECK_INTERVAL_SECONDS", "300"))
# Email rule engine cadence. Independent of the SMS threshold checker: rules are
# evaluated on their own schedule so a slow SMS query cannot delay email alerts.
ALERT_RULE_INTERVAL_SECONDS = int(os.environ.get("ALERT_RULE_INTERVAL_SECONDS", "300"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

# Per-group default tide model.  Single source of truth:
# scripts/default_models.json (also consumed by generate_group_dashboards.py so
# the dashboard's $model default and the SMS alert query stay in sync).
# The file is re-read whenever its mtime changes, so editing it takes effect
# within one CHECK_INTERVAL_SECONDS cycle — no service restart required.
# Groups without a "tide" entry fall back to "tide_astro" (customer template default).
DEFAULT_MODELS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "default_models.json"
)
_default_models_cache: dict[str, str] = {}
_default_models_mtime: float = 0.0


def get_default_tide_model(group_id: str) -> str:
    """Return the configured default tide model for ``group_id``.

    Re-reads ``default_models.json`` whenever the file's mtime changes so that
    operators can update defaults without restarting the alert service.
    Falls back to ``tide_astro`` when the file is missing/malformed or the
    group has no ``tide`` entry.
    """
    global _default_models_cache, _default_models_mtime

    try:
        mtime = os.path.getmtime(DEFAULT_MODELS_PATH)
    except OSError:
        # File missing — use whatever was last cached, else fall through.
        return _default_models_cache.get(group_id, "tide_astro")

    if mtime != _default_models_mtime:
        try:
            with open(DEFAULT_MODELS_PATH) as fh:
                data = json.load(fh)
            groups = data.get("groups", {}) if isinstance(data, dict) else {}
            new_cache: dict[str, str] = {}
            for gid, dtypes in groups.items():
                if (isinstance(gid, str) and not gid.startswith("_")
                        and isinstance(dtypes, dict)):
                    tide_model = dtypes.get("tide")
                    if isinstance(tide_model, str):
                        new_cache[gid] = tide_model
            _default_models_cache = new_cache
            _default_models_mtime = mtime
            log.info("Reloaded default_models.json (%d tide entries)",
                     len(new_cache))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Failed to reload %s: %s — using last known values",
                        DEFAULT_MODELS_PATH, exc)

    return _default_models_cache.get(group_id, "tide_astro")

# Reason: E.164 format validation — prevents malformed numbers reaching Twilio.
PHONE_RE = re.compile(r"^\+[1-9]\d{6,14}$")
# Reason: accept HH:MM (24-hour) for quiet-hours input.
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("alert_service")

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def get_db_conn() -> psycopg.Connection:
    """Open a new database connection."""
    return psycopg.connect(
        host=POSTGRES_HOST,
        port=int(POSTGRES_PORT),
        dbname=POSTGRES_DB,
        user=POSTGRES_USER,
        password=POSTGRES_PASSWORD,
    )


def db_execute(query: str, params: tuple | None = None) -> list[dict]:
    """Run a query and return rows as dicts."""
    with get_db_conn() as conn, conn.cursor() as cur:
        cur.execute(query, params)
        if cur.description is None:
            return []
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def db_mutate(query: str, params: tuple | None = None) -> int:
    """Run an INSERT/UPDATE/DELETE and return affected row count."""
    with get_db_conn() as conn, conn.cursor() as cur:
        cur.execute(query, params)
        conn.commit()
        return cur.rowcount


# ---------------------------------------------------------------------------
# Grafana auth helper
# ---------------------------------------------------------------------------


def authenticate_grafana_request() -> dict[str, Any] | None:
    """Validate caller via Grafana session cookie.

    Forwards the ``grafana_session`` cookie to Grafana's ``/api/user`` endpoint.
    Returns the user dict on success, ``None`` on failure.
    """
    session_cookie = request.cookies.get("grafana_session") or request.cookies.get(
        "grafana_session_expiry"
    )

    # Reason: also support basic-auth forwarding for admin testing with curl.
    auth_header = request.headers.get("Authorization", "")

    if not session_cookie and not auth_header:
        return None

    grafana_url = f"{GRAFANA_INTERNAL_URL}/api/user"
    req = urllib.request.Request(grafana_url)

    if session_cookie:
        req.add_header("Cookie", f"grafana_session={session_cookie}")
    if auth_header:
        req.add_header("Authorization", auth_header)

    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError) as exc:
        log.warning("Grafana auth check failed: %s", exc)

    return None


def get_user_teams(grafana_user: dict) -> list[dict]:
    """Fetch the authenticated user's team memberships from Grafana."""
    session_cookie = request.cookies.get("grafana_session") or request.cookies.get(
        "grafana_session_expiry"
    )
    auth_header = request.headers.get("Authorization", "")

    grafana_url = f"{GRAFANA_INTERNAL_URL}/api/user/teams"
    req = urllib.request.Request(grafana_url)

    if session_cookie:
        req.add_header("Cookie", f"grafana_session={session_cookie}")
    if auth_header:
        req.add_header("Authorization", auth_header)

    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError) as exc:
        log.warning("Grafana teams fetch failed: %s", exc)

    return []


def extract_group_ids(teams: list[dict]) -> list[str]:
    """Derive group_id values from Grafana team names.

    Team names like 'Portrichey' or 'Corpus Christi' map to group_ids like
    ``grp_portrichey`` or ``grp_corpuschristi`` in the database.  Rather than reverse-
    engineering the naming convention, we fetch all distinct group_ids from the DB
    and match against team names using a normalized substring check.
    """
    # Reason: skip meta-teams that don't correspond to customer groups.
    skip_teams = {"internal", "customers"}
    team_names = [
        t.get("name", "").strip().lower()
        for t in teams
        if t.get("name", "").strip().lower() not in skip_teams
    ]
    if not team_names:
        return []

    try:
        rows = db_execute(
            "SELECT DISTINCT group_id FROM forecast_data WHERE tidemean IS NOT NULL"
        )
    except Exception as exc:
        log.error("Failed to query group_ids: %s", exc)
        return []

    all_group_ids = [r["group_id"] for r in rows]
    matched: list[str] = []

    for gid in all_group_ids:
        # Reason: normalize both sides by stripping prefixes, underscores, and
        # spaces so 'grp_portrichey' matches team 'Port Richey' and
        # 'grp_clearwater' matches 'Clearwater'.
        gid_norm = gid.replace("grp_", "").replace("_", "")
        for tname in team_names:
            tname_norm = tname.replace(" ", "")
            if gid_norm in tname_norm or tname_norm in gid_norm:
                matched.append(gid)
                break

    return matched


def get_allowed_groups(user: dict) -> list[str] | None:
    """Return the list of group_ids this user may access, or None for admins."""
    if _is_admin(user):
        return None  # Admins see all groups.
    teams = get_user_teams(user)
    return extract_group_ids(teams)


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------

app = Flask(__name__)


def _error(msg: str, status: int = 400) -> tuple[Response, int]:
    return jsonify({"error": msg}), status


def _parse_time(val: str | None) -> dt_time | None:
    """Parse an HH:MM string into a ``datetime.time``, or return None."""
    if not val:
        return None
    val = val.strip()
    m = TIME_RE.match(val)
    if not m:
        return None
    return dt_time(int(m.group(1)), int(m.group(2)))


def _in_quiet_window(quiet_start: dt_time | str | None,
                     quiet_end: dt_time | str | None,
                     tz_name: str | None = None) -> bool:
    """Return True if the current local time falls within quiet hours.

    Uses the subscription's IANA timezone (e.g. 'America/New_York') so quiet
    hours are evaluated in the user's local time.  Falls back to UTC if the
    timezone is missing or invalid.  Handles wrap-around midnight.
    """
    if quiet_start is None or quiet_end is None:
        return False
    # Reason: DB may return time objects or strings depending on driver version.
    if isinstance(quiet_start, str):
        quiet_start = _parse_time(quiet_start)
    if isinstance(quiet_end, str):
        quiet_end = _parse_time(quiet_end)
    if quiet_start is None or quiet_end is None:
        return False

    try:
        tz = ZoneInfo(tz_name) if tz_name else timezone.utc
    except (KeyError, Exception):
        tz = timezone.utc
    now_t = datetime.now(tz).time()
    if quiet_start <= quiet_end:
        return quiet_start <= now_t <= quiet_end
    # Wraps midnight: e.g. 22:00 → 06:00
    return now_t >= quiet_start or now_t <= quiet_end


def _require_auth() -> dict[str, Any] | tuple[Response, int]:
    """Authenticate and return Grafana user dict, or an error response."""
    user = authenticate_grafana_request()
    if user is None:
        return _error("Authentication required", 401)
    return user


def _is_admin(user: dict) -> bool:
    role = (user.get("orgRole") or user.get("role") or "").lower()
    return user.get("isGrafanaAdmin", False) or role in ("admin", "editor")


# ---------------------------------------------------------------------------
# Email alert rules — operator UI
#
# Gated to these Grafana logins only (the customer-facing rollout comes later).
# Both are allowed to see every group's rules, so the list/detail endpoints do
# NOT filter by group for them. Add a login here to grant the same access.
# ---------------------------------------------------------------------------
ALERT_UI_ADMINS = {"admin", "matt"}


def _is_alert_ui_admin(user: dict) -> bool:
    return (user.get("login") or "").strip().lower() in ALERT_UI_ADMINS


def _require_alert_ui_admin() -> dict[str, Any] | tuple[Response, int]:
    user = authenticate_grafana_request()
    if user is None:
        return _error("Authentication required", 401)
    if not _is_alert_ui_admin(user):
        return _error("Not authorized", 403)
    return user


def _validate_rule_payload(data: dict, *, partial: bool = False) -> tuple[dict, str | None]:
    """Validate and normalise a rule payload. Returns (clean, error)."""
    clean: dict[str, Any] = {}

    def has(key: str) -> bool:
        return key in data

    if has("group_id"):
        active_groups = {r["group_id"] for r in db_execute(
            "SELECT group_id FROM customer_groups")}
        if data["group_id"] not in active_groups:
            return {}, f"unknown group_id {data['group_id']!r}"
        clean["group_id"] = data["group_id"]
    elif not partial:
        return {}, "group_id is required"

    if has("label"):
        label = (data["label"] or "").strip()
        if not 3 <= len(label) <= 200:
            return {}, "label must be 3-200 characters"
        clean["label"] = label
    elif not partial:
        return {}, "label is required"

    if has("email"):
        email = (data["email"] or "").strip()
        if not mailer.ADDRESS_RE.match(email):
            return {}, "email must be a valid address"
        clean["email"] = email
    elif not partial:
        return {}, "email is required"

    if has("metric"):
        metric = (data["metric"] or "").strip()
        if metric not in alert_engine.ALLOWED_METRICS:
            allowed = ", ".join(sorted(alert_engine.ALLOWED_METRICS))
            return {}, f"metric must be one of: {allowed}"
        clean["metric"] = metric
        # Reason: product is derived, never trusted from the client, so a rule
        # can never pair (product=tide, metric=probvis15).
        clean["product"] = alert_engine.ALLOWED_METRICS[metric][0]
    elif not partial:
        return {}, "metric is required"

    if has("comparator"):
        if data["comparator"] not in ("above", "below"):
            return {}, "comparator must be 'above' or 'below'"
        clean["comparator"] = data["comparator"]
    elif not partial:
        return {}, "comparator is required"

    if has("threshold_value"):
        try:
            threshold = float(data["threshold_value"])
        except (TypeError, ValueError):
            return {}, "threshold_value must be a number"
        metric = clean.get("metric") or data.get("metric")
        if metric in alert_engine.PROBABILITY_METRICS and not 0 <= threshold <= 1:
            return {}, "probability thresholds are fractions: 0.5 means 50%"
        if threshold < -1000 or threshold > 1000:
            return {}, "threshold_value is out of range"
        clean["threshold_value"] = threshold
    elif not partial:
        return {}, "threshold_value is required"

    if has("lead_window_hours"):
        try:
            window = int(data["lead_window_hours"])
        except (TypeError, ValueError):
            return {}, "lead_window_hours must be an integer"
        if not 1 <= window <= 168:
            return {}, "lead_window_hours must be between 1 and 168"
        clean["lead_window_hours"] = window
    elif not partial:
        return {}, "lead_window_hours is required"

    if has("cooldown_minutes"):
        try:
            cooldown = int(data["cooldown_minutes"])
        except (TypeError, ValueError):
            return {}, "cooldown_minutes must be an integer"
        if not 0 <= cooldown <= 10080:
            return {}, "cooldown_minutes must be between 0 and 10080"
        clean["cooldown_minutes"] = cooldown

    for key, max_len in (("timezone", 64), ("model", 64), ("locid", 64)):
        if has(key) and data[key] not in (None, ""):
            value = str(data[key]).strip()
            if len(value) > max_len:
                return {}, f"{key} is too long"
            clean[key] = value

    if has("enabled"):
        clean["enabled"] = bool(data["enabled"])

    return clean, None


@app.route("/api/alerts/rules/options", methods=["GET"])
def rule_options():
    """Data the rule form needs: groups, and the metrics it may choose."""
    user = _require_alert_ui_admin()
    if isinstance(user, tuple):
        return user

    groups = db_execute(
        "SELECT group_id, display_name FROM customer_groups ORDER BY display_name")
    metrics = [
        {"metric": metric, "product": product, "label": label}
        for metric, (product, label) in sorted(alert_engine.ALLOWED_METRICS.items())
    ]
    # Reason: surfaced so the UI can show which model will actually be evaluated
    # instead of implying the form controls it.
    defaults = {}
    for g in groups:
        defaults[g["group_id"]] = {
            product: alert_engine.resolve_model(g["group_id"], product, None)
            for product in ("visibility", "tide", "wind")
        }
    return jsonify({"groups": groups, "metrics": metrics, "defaults": defaults})


@app.route("/api/alerts/rules", methods=["GET"])
def list_rules():
    """All rules across all groups (operator view)."""
    user = _require_alert_ui_admin()
    if isinstance(user, tuple):
        return user

    rows = db_execute("""
        SELECT r.id, r.group_id, r.label, r.product, r.model, r.locid, r.metric,
               r.comparator, r.threshold_value, r.lead_window_hours,
               r.cooldown_minutes, r.timezone, r.enabled, r.created_at, r.updated_at,
               c.email, c.display_name AS contact_name,
               g.display_name AS group_name,
               COALESCE((SELECT count(*) FROM alert_state s
                         WHERE s.rule_id = r.id AND s.state = 'firing'), 0) AS firing_count,
               (SELECT max(s.last_notified_at) FROM alert_state s
                WHERE s.rule_id = r.id) AS last_notified_at
        FROM alert_rules r
        JOIN alert_contacts c ON c.id = r.contact_id
        LEFT JOIN customer_groups g ON g.group_id = r.group_id
        ORDER BY r.group_id, r.id
    """)
    for row in rows:
        for key in ("created_at", "updated_at", "last_notified_at"):
            if isinstance(row.get(key), datetime):
                row[key] = row[key].isoformat()
        row["threshold_value"] = float(row["threshold_value"])
    return jsonify(rows)


@app.route("/api/alerts/rules", methods=["POST"])
def create_rule():
    """Create a rule. Creates/reactivates the recipient contact as needed."""
    user = _require_alert_ui_admin()
    if isinstance(user, tuple):
        return user

    data = request.get_json(silent=True) or {}
    clean, err = _validate_rule_payload(data)
    if err:
        return _error(err)

    contact = db_execute("""
        INSERT INTO alert_contacts (group_id, email, is_active)
        VALUES (%s, %s, TRUE)
        ON CONFLICT (group_id, lower(email)) DO UPDATE
            SET is_active = TRUE, updated_at = NOW()
        RETURNING id
    """, (clean["group_id"], clean["email"]))
    contact_id = contact[0]["id"]

    created = db_execute("""
        INSERT INTO alert_rules (
            group_id, label, contact_id, product, model, locid, metric,
            comparator, threshold_value, lead_window_hours, cooldown_minutes,
            timezone, enabled)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)
        ON CONFLICT (group_id, label) DO NOTHING
        RETURNING id
    """, (clean["group_id"], clean["label"], contact_id, clean["product"],
          clean.get("model"), clean.get("locid"), clean["metric"],
          clean["comparator"], clean["threshold_value"],
          clean["lead_window_hours"], clean.get("cooldown_minutes", 360),
          clean.get("timezone", "America/New_York")))
    if not created:
        return _error(f"a rule named {clean['label']!r} already exists for that group", 409)

    log.info("Rule %s created by %s: %s", created[0]["id"], user.get("login"), clean["label"])
    return jsonify({"id": created[0]["id"], "message": "Rule created"}), 201


@app.route("/api/alerts/rules/<int:rule_id>", methods=["PUT"])
def update_rule(rule_id: int):
    """Update a rule (enable/disable, threshold, window, recipient, label)."""
    user = _require_alert_ui_admin()
    if isinstance(user, tuple):
        return user

    existing = db_execute("SELECT * FROM alert_rules WHERE id = %s", (rule_id,))
    if not existing:
        return _error("Rule not found", 404)

    data = request.get_json(silent=True) or {}
    clean, err = _validate_rule_payload(data, partial=True)
    if err:
        return _error(err)

    sets: list[str] = []
    params: list[Any] = []
    for column in ("label", "metric", "product", "comparator", "threshold_value",
                   "lead_window_hours", "cooldown_minutes", "timezone", "model",
                   "locid", "enabled"):
        if column in clean:
            sets.append(f"{column} = %s")
            params.append(clean[column])

    if "email" in clean:
        contact = db_execute("""
            INSERT INTO alert_contacts (group_id, email, is_active)
            VALUES (%s, %s, TRUE)
            ON CONFLICT (group_id, lower(email)) DO UPDATE
                SET is_active = TRUE, updated_at = NOW()
            RETURNING id
        """, (existing[0]["group_id"], clean["email"]))
        sets.append("contact_id = %s")
        params.append(contact[0]["id"])

    if not sets:
        return _error("No fields to update")

    sets.append("updated_at = NOW()")
    params.append(rule_id)
    try:
        db_mutate(f"UPDATE alert_rules SET {', '.join(sets)} WHERE id = %s", tuple(params))
    except Exception as exc:  # noqa: BLE001 - unique label collision
        log.warning("Rule %s update failed: %s", rule_id, exc)
        return _error("Update failed (a rule with that name may already exist)", 409)

    log.info("Rule %s updated by %s", rule_id, user.get("login"))
    return jsonify({"message": "Rule updated"})


@app.route("/api/alerts/rules/<int:rule_id>", methods=["DELETE"])
def delete_rule(rule_id: int):
    """Delete a rule and its state (cascade)."""
    user = _require_alert_ui_admin()
    if isinstance(user, tuple):
        return user

    count = db_mutate("DELETE FROM alert_rules WHERE id = %s", (rule_id,))
    if not count:
        return _error("Rule not found", 404)
    log.info("Rule %s deleted by %s", rule_id, user.get("login"))
    return jsonify({"message": "Rule deleted"})


@app.route("/api/alerts/health", methods=["GET"])
def health():
    """Health check endpoint.

    Reports the mail configuration so an operator can tell *which* transport is
    live without reading container env. Deliberately exposes no secrets — only
    whether each credential is present and which address mail would come from.
    """
    try:
        mail_status = {
            "transport": mailer.transport(),
            "from_address": mailer.from_address() or None,
            "reply_to": mailer.reply_to_address() or None,
            "credentials_present": bool(
                os.environ.get("SENDGRID_API_KEY")
                or (os.environ.get("ALERT_SMTP_USER")
                    and os.environ.get("ALERT_SMTP_PASSWORD"))
            ),
        }
    except Exception as exc:  # noqa: BLE001 - health must never 500
        mail_status = {"error": str(exc)}

    return jsonify({"status": "ok", "mail": mail_status})


@app.route("/api/alerts/subscriptions", methods=["GET"])
def list_subscriptions():
    """List alert subscriptions for the authenticated user."""
    user = _require_auth()
    if isinstance(user, tuple):
        return user

    login = user.get("login", "")

    if _is_admin(user):
        # Admins see all subscriptions.
        rows = db_execute(
            "SELECT * FROM alert_subscriptions ORDER BY created_at DESC"
        )
    else:
        rows = db_execute(
            "SELECT * FROM alert_subscriptions WHERE grafana_login = %s ORDER BY created_at DESC",
            (login,),
        )

    # Reason: serialize datetime and time objects for JSON response.
    for row in rows:
        for key in ("last_triggered_at", "created_at", "updated_at"):
            if isinstance(row.get(key), datetime):
                row[key] = row[key].isoformat()
        for key in ("quiet_start", "quiet_end"):
            if isinstance(row.get(key), dt_time):
                row[key] = row[key].strftime("%H:%M")

    return jsonify(rows)


# ---------------------------------------------------------------------------
# SMS Terms & Consent page — public, no auth required.
# Provides the URL that Twilio needs as proof of consumer opt-in.
# ---------------------------------------------------------------------------

SMS_TERMS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Skywind Solutions – SMS Alert Terms &amp; Consent</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
         max-width: 700px; margin: 40px auto; padding: 0 20px; line-height: 1.6; color: #222; }
  h1 { font-size: 1.5rem; }
  h2 { font-size: 1.15rem; margin-top: 1.5em; }
  ul { padding-left: 1.4em; }
  .updated { color: #666; font-size: 0.85rem; }
</style>
</head>
<body>
<h1>Skywind Solutions &ndash; SMS Alert Terms &amp; Consent</h1>
<p class="updated">Last updated: April 7, 2026</p>

<h2>What You Are Signing Up For</h2>
<p>By enabling SMS tide alerts on the Skywind Solutions dashboard, you consent to
receive automated text messages when tide levels at your selected locations cross
thresholds you have configured. These are <strong>transactional, alert-only
messages</strong> &mdash; we will never send marketing or promotional content.</p>

<h2>Message Frequency</h2>
<p>Message frequency varies based on your alert configuration and tide conditions.
You control the minimum time between messages (cooldown) and optional quiet hours
when no messages will be sent.</p>

<h2>Message &amp; Data Rates</h2>
<p>Standard message and data rates from your wireless carrier may apply.</p>

<h2>How to Opt Out</h2>
<p>You can stop receiving SMS alerts at any time by:</p>
<ul>
  <li>Deleting or disabling your alert subscriptions in the Skywind dashboard, or</li>
  <li>Replying <strong>STOP</strong> to any message you receive from us.</li>
</ul>

<h2>Consent Collection</h2>
<p>Consent is collected electronically through our dashboard. When creating an SMS
alert subscription, the user must check a consent checkbox confirming they have
read and agree to these terms before the subscription can be saved. The timestamp
of consent is recorded alongside the subscription.</p>

<h2>Privacy</h2>
<p>Phone numbers are stored solely for the purpose of delivering tide alerts and
are not shared with third parties. See our full privacy policy for details.</p>
</body>
</html>"""


@app.route("/api/alerts/sms-terms", methods=["GET"])
def sms_terms():
    """Public SMS consent/terms page — no authentication required."""
    return SMS_TERMS_HTML, 200, {"Content-Type": "text/html; charset=utf-8"}


# ---------------------------------------------------------------------------
# Opt-in form screenshot — public page showing what the consent UI looks like.
# Provides a URL for Twilio toll-free verification (proof of opt-in collection).
# ---------------------------------------------------------------------------

OPT_IN_FORM_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Skywind Solutions – SMS Opt-In Form</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
         max-width: 750px; margin: 40px auto; padding: 0 20px; line-height: 1.6; color: #222; }
  h1 { font-size: 1.4rem; }
  p.desc { color: #555; font-size: 0.95rem; margin-bottom: 24px; }
  .modal {
    background: #1a1f29; border: 1px solid rgba(255,255,255,0.12);
    border-radius: 8px; padding: 24px; width: 520px; max-width: 100%;
    font-family: sans-serif; color: #ddd; margin: 0 auto;
  }
  .modal h3 { margin: 0 0 16px; font-size: 16px; font-weight: 600; color: #eee; }
  .modal h4 { margin: 16px 0 10px; font-size: 14px; font-weight: 600; color: #ccc; }
  .field-label { display: block; font-size: 12px; color: #999; margin-bottom: 4px; }
  .field-input {
    width: 100%; padding: 8px 10px; border: 1px solid rgba(255,255,255,0.15);
    border-radius: 4px; background: rgba(255,255,255,0.06); color: #ddd;
    font-size: 13px; box-sizing: border-box; margin-bottom: 10px; height: 40px;
  }
  select.field-input { appearance: auto; -webkit-appearance: menulist; line-height: 40px; }
  .consent-box {
    margin: 12px 0; padding: 10px 12px; display: flex; align-items: flex-start; gap: 8px;
    border: 1px solid rgba(255,255,255,0.12); border-radius: 6px;
    background: rgba(255,255,255,0.03);
  }
  .consent-box input[type=checkbox] {
    margin-top: 2px; flex-shrink: 0; width: 20px; height: 20px; cursor: pointer;
    accent-color: #6e9fff; outline: 2px solid rgba(255,255,255,0.4);
    outline-offset: 1px; border-radius: 3px; color-scheme: dark;
  }
  .consent-box label {
    font-size: 12px; color: #bbb; cursor: pointer; line-height: 1.4;
  }
  .consent-box a { color: #6e9fff; text-decoration: underline; }
  .btn-row { display: flex; gap: 8px; margin-top: 14px; }
  .btn {
    padding: 8px 20px; border: none; border-radius: 4px; font-size: 13px;
    cursor: pointer; font-weight: 500;
  }
  .btn-cancel { background: rgba(255,255,255,0.08); color: #aaa; }
  .btn-add { background: #3871e0; color: #fff; }
  .annotation {
    margin-top: 24px; padding: 16px; background: #f0f7ff; border: 1px solid #c2d9f2;
    border-radius: 6px; font-size: 0.9rem; color: #333;
  }
  .annotation strong { color: #1a5dab; }
  .arrow { color: #ff5705; font-weight: bold; font-size: 18px; margin-right: 4px; }
</style>
</head>
<body>
<h1>Skywind Solutions &ndash; SMS Alert Opt-In Form</h1>
<p class="desc">This page shows the SMS alert subscription form as it appears in the
Skywind Solutions dashboard. Users must check the consent checkbox before a subscription
can be created.</p>

<div class="modal">
  <h3>SMS Alert Settings</h3>
  <h4>New Alert Subscription</h4>

  <span class="field-label">Group</span>
  <select class="field-input"><option>Port Richey</option></select>

  <span class="field-label">Location</span>
  <select class="field-input"><option>Port Richey</option></select>

  <span class="field-label">Phone Number (E.164, e.g. +15551234567)</span>
  <input type="tel" class="field-input" value="+15551234567" readonly>

  <div class="consent-box">
    <input type="checkbox" checked id="consent-demo">
    <label for="consent-demo">
      <span class="arrow">&rarr;</span>
      I agree to receive automated SMS tide alerts and acknowledge the
      <a href="/api/alerts/sms-terms" target="_blank">SMS Alert Terms</a>.
      Msg &amp; data rates may apply. Reply STOP to opt out.
    </label>
  </div>

  <span class="field-label">Alert When Tide Goes...</span>
  <select class="field-input"><option>Above</option></select>

  <span class="field-label">Threshold Value (ft)</span>
  <input type="number" class="field-input" value="0.25" readonly>

  <span class="field-label">Minimum Time Between Alerts</span>
  <select class="field-input"><option>1 hour</option></select>

  <div class="btn-row">
    <button class="btn btn-cancel" type="button">Cancel</button>
    <button class="btn btn-add" type="button">Add Alert</button>
  </div>
</div>

<div class="annotation">
  <strong>How consent is collected:</strong> The checkbox above (highlighted with an arrow)
  must be checked before the &ldquo;Add Alert&rdquo; button will submit the form.
  If unchecked, the user sees an error: &ldquo;You must agree to the SMS Alert Terms.&rdquo;
  The checkbox links to the full
  <a href="/api/alerts/sms-terms">SMS Alert Terms &amp; Consent</a> page.
  Upon submission, a <code>consented_at</code> timestamp is recorded in the database
  alongside the subscription.
</div>
</body>
</html>"""


@app.route("/api/alerts/opt-in-form", methods=["GET"])
def opt_in_form():
    """Public page showing the opt-in form with consent checkbox."""
    return OPT_IN_FORM_HTML, 200, {"Content-Type": "text/html; charset=utf-8"}


# ---------------------------------------------------------------------------
# User Guide — requires Grafana session (any logged-in user).
# HTML and images are served from USER_GUIDE_DIR (volume-mounted at runtime).
# ---------------------------------------------------------------------------

USER_GUIDE_DIR = os.environ.get("USER_GUIDE_DIR", "/app/user-guide")


@app.route("/api/alerts/user-guide", methods=["GET"])
def user_guide():
    """Serve the dashboard user guide HTML (authenticated users only)."""
    user = authenticate_grafana_request()
    if not user:
        return Response("Unauthorized – please log in to the dashboard first.", status=401)
    return send_from_directory(USER_GUIDE_DIR, "index.html")


@app.route("/api/alerts/user-guide/images/<path:filename>", methods=["GET"])
def user_guide_image(filename: str):
    """Serve user-guide screenshot images (authenticated users only)."""
    user = authenticate_grafana_request()
    if not user:
        return Response("Unauthorized", status=401)
    images_dir = os.path.join(USER_GUIDE_DIR, "images")
    return send_from_directory(images_dir, filename)


@app.route("/api/alerts/subscriptions", methods=["POST"])
def create_subscription():
    """Create a new alert subscription."""
    user = _require_auth()
    if isinstance(user, tuple):
        return user

    data = request.get_json(silent=True)
    if not data:
        return _error("JSON body required")

    phone = (data.get("phone_number") or "").strip()
    location_id = (data.get("location_id") or "").strip()
    location_name = (data.get("location_name") or "").strip()
    alert_type = (data.get("alert_type") or "").strip().lower()
    group_id = (data.get("group_id") or "").strip()

    try:
        threshold = float(data.get("threshold_value", ""))
    except (ValueError, TypeError):
        return _error("threshold_value must be a number")

    if not PHONE_RE.match(phone):
        return _error("phone_number must be E.164 format (e.g. +15551234567)")

    if alert_type not in ("above", "below"):
        return _error("alert_type must be 'above' or 'below'")

    if not location_id:
        return _error("location_id is required")

    if not group_id:
        return _error("group_id is required")

    login = user.get("login", "")

    # Reason: non-admin users can only create subscriptions for groups they belong to.
    allowed = get_allowed_groups(user)
    if allowed is not None and group_id not in allowed:
        return _error("Not authorized for this group", 403)

    cooldown = int(data.get("cooldown_minutes", 60))

    quiet_start = _parse_time(data.get("quiet_start"))
    quiet_end = _parse_time(data.get("quiet_end"))
    if (quiet_start is None) != (quiet_end is None):
        return _error("Both quiet_start and quiet_end are required, or neither")

    if not data.get("sms_consent"):
        return _error("SMS consent is required")

    tz_name = (data.get("timezone") or "America/New_York").strip()

    db_mutate(
        """INSERT INTO alert_subscriptions
               (group_id, grafana_login, phone_number, location_id,
                location_name, alert_type, threshold_value, cooldown_minutes,
                quiet_start, quiet_end, timezone, consented_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
        (group_id, login, phone, location_id, location_name, alert_type,
         threshold, cooldown, quiet_start, quiet_end, tz_name),
    )

    log.info(
        "Created alert subscription: user=%s, location=%s, type=%s, threshold=%s",
        login, location_id, alert_type, threshold,
    )

    return jsonify({"message": "Subscription created"}), 201


@app.route("/api/alerts/subscriptions/<int:sub_id>", methods=["PUT"])
def update_subscription(sub_id: int):
    """Update an existing alert subscription."""
    user = _require_auth()
    if isinstance(user, tuple):
        return user

    data = request.get_json(silent=True)
    if not data:
        return _error("JSON body required")

    login = user.get("login", "")

    # Verify ownership (admins can update any).
    existing = db_execute(
        "SELECT * FROM alert_subscriptions WHERE id = %s", (sub_id,)
    )
    if not existing:
        return _error("Subscription not found", 404)
    if not _is_admin(user) and existing[0]["grafana_login"] != login:
        return _error("Not authorized", 403)

    updates: list[str] = []
    params: list[Any] = []

    if "phone_number" in data:
        phone = (data["phone_number"] or "").strip()
        if not PHONE_RE.match(phone):
            return _error("phone_number must be E.164 format")
        updates.append("phone_number = %s")
        params.append(phone)

    if "alert_type" in data:
        at = (data["alert_type"] or "").strip().lower()
        if at not in ("above", "below"):
            return _error("alert_type must be 'above' or 'below'")
        updates.append("alert_type = %s")
        params.append(at)

    if "threshold_value" in data:
        try:
            tv = float(data["threshold_value"])
        except (ValueError, TypeError):
            return _error("threshold_value must be a number")
        updates.append("threshold_value = %s")
        params.append(tv)

    if "enabled" in data:
        updates.append("enabled = %s")
        params.append(bool(data["enabled"]))

    if "cooldown_minutes" in data:
        updates.append("cooldown_minutes = %s")
        params.append(int(data["cooldown_minutes"]))

    if "quiet_start" in data or "quiet_end" in data:
        qs = _parse_time(data.get("quiet_start"))
        qe = _parse_time(data.get("quiet_end"))
        updates.append("quiet_start = %s")
        params.append(qs)
        updates.append("quiet_end = %s")
        params.append(qe)

    if "timezone" in data:
        updates.append("timezone = %s")
        params.append((data["timezone"] or "America/New_York").strip())

    if not updates:
        return _error("No fields to update")

    updates.append("updated_at = NOW()")
    params.append(sub_id)

    db_mutate(
        f"UPDATE alert_subscriptions SET {', '.join(updates)} WHERE id = %s",
        tuple(params),
    )

    log.info("Updated subscription %d for user %s", sub_id, login)
    return jsonify({"message": "Subscription updated"})


@app.route("/api/alerts/subscriptions/<int:sub_id>", methods=["DELETE"])
def delete_subscription(sub_id: int):
    """Delete an alert subscription."""
    user = _require_auth()
    if isinstance(user, tuple):
        return user

    login = user.get("login", "")

    existing = db_execute(
        "SELECT * FROM alert_subscriptions WHERE id = %s", (sub_id,)
    )
    if not existing:
        return _error("Subscription not found", 404)
    if not _is_admin(user) and existing[0]["grafana_login"] != login:
        return _error("Not authorized", 403)

    db_mutate("DELETE FROM alert_subscriptions WHERE id = %s", (sub_id,))

    log.info("Deleted subscription %d for user %s", sub_id, login)
    return jsonify({"message": "Subscription deleted"})


@app.route("/api/alerts/locations", methods=["GET"])
def list_locations():
    """List available tide locations, optionally filtered by group_id."""
    user = _require_auth()
    if isinstance(user, tuple):
        return user

    group_id = request.args.get("group_id", "").strip()

    allowed = get_allowed_groups(user)

    # Reason: non-admin users can only query locations within their allowed groups.
    if group_id:
        if allowed is not None and group_id not in allowed:
            return _error("Not authorized for this group", 403)
        rows = db_execute(
            """SELECT DISTINCT locid, locname, group_id
                 FROM forecast_data
                WHERE tidemean IS NOT NULL AND group_id = %s
                ORDER BY locname""",
            (group_id,),
        )
    elif allowed is None:
        rows = db_execute(
            """SELECT DISTINCT locid, locname, group_id
                 FROM forecast_data
                WHERE tidemean IS NOT NULL
                ORDER BY group_id, locname"""
        )
    else:
        return _error("group_id parameter required")

    return jsonify(rows)


@app.route("/api/alerts/groups", methods=["GET"])
def list_groups():
    """List available group_ids that have tide data."""
    user = _require_auth()
    if isinstance(user, tuple):
        return user

    allowed = get_allowed_groups(user)

    if allowed is None:
        # Admin — return all groups.
        rows = db_execute(
            """SELECT DISTINCT group_id
                 FROM forecast_data
                WHERE tidemean IS NOT NULL
                ORDER BY group_id"""
        )
        return jsonify([r["group_id"] for r in rows])

    if not allowed:
        return jsonify([])

    # Reason: parameterized IN-clause via ANY to keep it injection-safe.
    rows = db_execute(
        """SELECT DISTINCT group_id
             FROM forecast_data
            WHERE tidemean IS NOT NULL AND group_id = ANY(%s)
            ORDER BY group_id""",
        (allowed,),
    )
    return jsonify([r["group_id"] for r in rows])


# ---------------------------------------------------------------------------
# Twilio SMS
# ---------------------------------------------------------------------------


def send_sms(to_number: str, body: str) -> bool:
    """Send an SMS via Twilio REST API.

    Returns True on success, False on failure.  Uses urllib (no third-party
    Twilio SDK) to keep dependencies minimal.
    """
    if not all([TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER]):
        log.warning("Twilio credentials not configured — skipping SMS to %s", to_number)
        return False

    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"
    payload = urllib.parse.urlencode({
        "To": to_number,
        "From": TWILIO_FROM_NUMBER,
        "Body": body,
    }).encode()

    req = urllib.request.Request(url, data=payload, method="POST")
    # Reason: Twilio uses HTTP Basic Auth with SID:Token.
    import base64
    credentials = base64.b64encode(
        f"{TWILIO_ACCOUNT_SID}:{TWILIO_AUTH_TOKEN}".encode()
    ).decode()
    req.add_header("Authorization", f"Basic {credentials}")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status in (200, 201):
                log.info("SMS sent to %s", to_number)
                return True
            log.error("Twilio returned status %d", resp.status)
    except urllib.error.HTTPError as exc:
        log.error("Twilio HTTP error %d: %s", exc.code, exc.read().decode()[:200])
    except (urllib.error.URLError, OSError) as exc:
        log.error("Twilio request failed: %s", exc)

    return False


# ---------------------------------------------------------------------------
# Background alert checker
# ---------------------------------------------------------------------------


def check_alerts() -> None:
    """Query active subscriptions and trigger SMS when thresholds are breached.

    For each subscription, scans the next 7 days of forecast data using the
    group's default tide model (tide_astro or tide_nbm).  For tide_nbm, only
    the most recent forecast run (MAX startdt) is used.  If any timestamps
    breach the threshold, sends an SMS listing up to 3 breach times.
    Respects cooldown_minutes to avoid repeat alerts.
    """
    log.debug("Running alert check cycle")

    try:
        subs = db_execute(
            """SELECT * FROM alert_subscriptions
                WHERE enabled = TRUE
                  AND (last_triggered_at IS NULL
                       OR last_triggered_at < NOW() - (cooldown_minutes || ' minutes')::INTERVAL)"""
        )
    except Exception as exc:
        log.error("Failed to fetch subscriptions: %s", exc)
        return

    if not subs:
        log.debug("No active subscriptions to check")
        return

    # Group subscriptions by (group_id, location_id) pair.
    pairs = {(s["group_id"], s["location_id"]) for s in subs}

    # For each pair, fetch all future breach-eligible rows using the correct model.
    # Key: (group_id, loc_id) → list of (timestamp, tidemean) rows.
    forecast_rows: dict[tuple[str, str], list[dict]] = {}

    for group_id, loc_id in pairs:
        model = get_default_tide_model(group_id)

        try:
            if model == "tide_nbm":
                # For tide_nbm, restrict to the most recent forecast run.
                rows = db_execute(
                    """SELECT timestamp, tidemean FROM forecast_data
                        WHERE group_id = %s
                          AND locid = %s
                          AND model = 'tide_nbm'
                          AND tidemean IS NOT NULL
                          AND timestamp >= NOW()
                          AND timestamp <= NOW() + INTERVAL '7 days'
                          AND startdt = (
                              SELECT MAX(startdt) FROM forecast_data
                              WHERE group_id = %s
                                AND locid = %s
                                AND model = 'tide_nbm'
                                AND tidemean IS NOT NULL
                                AND timestamp >= NOW()
                          )
                        ORDER BY timestamp""",
                    (group_id, loc_id, group_id, loc_id),
                )
            else:
                # tide_astro — no startdt filtering needed (startdt is NULL).
                rows = db_execute(
                    """SELECT timestamp, tidemean FROM forecast_data
                        WHERE group_id = %s
                          AND locid = %s
                          AND model = %s
                          AND tidemean IS NOT NULL
                          AND timestamp >= NOW()
                          AND timestamp <= NOW() + INTERVAL '7 days'
                        ORDER BY timestamp""",
                    (group_id, loc_id, model),
                )

            forecast_rows[(group_id, loc_id)] = rows or []
        except Exception as exc:
            log.error("Failed to query tide for %s/%s (model=%s): %s",
                      group_id, loc_id, model, exc)

    triggered_count = 0
    for sub in subs:
        key = (sub["group_id"], sub["location_id"])
        rows = forecast_rows.get(key, [])
        if not rows:
            continue

        # Reason: skip this subscription if current time falls within quiet hours.
        if _in_quiet_window(sub.get("quiet_start"), sub.get("quiet_end"),
                            sub.get("timezone")):
            continue

        threshold = sub["threshold_value"]

        # Find all timestamps where the threshold is breached.
        breaches = []
        for row in rows:
            value = float(row["tidemean"])
            if sub["alert_type"] == "above" and value >= threshold:
                breaches.append((row["timestamp"], value))
            elif sub["alert_type"] == "below" and value <= threshold:
                breaches.append((row["timestamp"], value))

        if not breaches:
            continue

        loc_display = sub["location_name"] or sub["location_id"]
        direction = "above" if sub["alert_type"] == "above" else "below"
        units = "ft"

        # Build message with up to 3 breach times.
        detail_lines = []
        try:
            sub_tz = ZoneInfo(sub.get("timezone") or "America/New_York")
        except (KeyError, Exception):
            sub_tz = ZoneInfo("America/New_York")
        for ts, val in breaches[:3]:
            try:
                ts_local = ts.astimezone(sub_tz)
                tz_abbr = ts_local.strftime("%Z")
                ts_str = ts_local.strftime(f"%b %d %I:%M %p {tz_abbr}")
            except Exception:
                ts_str = str(ts)
            detail_lines.append(f"  {ts_str}: {val:.2f} {units}")

        extra = ""
        if len(breaches) > 3:
            extra = f" (+{len(breaches) - 3} more times)"

        body = (
            f"SkyWind Tide Alert: {loc_display} water level will go "
            f"{direction} your threshold of {threshold:.2f} {units} "
            f"in the next 7 days{extra}:\n"
            + "\n".join(detail_lines)
        )

        if send_sms(sub["phone_number"], body):
            try:
                db_mutate(
                    "UPDATE alert_subscriptions SET last_triggered_at = NOW() WHERE id = %s",
                    (sub["id"],),
                )
                triggered_count += 1
            except Exception as exc:
                log.error("Failed to update last_triggered_at for sub %d: %s", sub["id"], exc)

    if triggered_count:
        log.info("Alert check complete: %d alerts triggered", triggered_count)
    else:
        log.debug("Alert check complete: no thresholds breached")


def alert_checker_loop() -> None:
    """Background loop that periodically runs alert checks."""
    log.info("Alert checker started (interval=%ds)", CHECK_INTERVAL_SECONDS)
    while True:
        try:
            check_alerts()
        except Exception as exc:
            log.error("Unhandled error in alert checker: %s", exc)
        time.sleep(CHECK_INTERVAL_SECONDS)


def rule_engine_loop() -> None:
    """Background loop for the email rule engine (alert_rules table).

    Kept separate from the SMS checker so a slow threshold query can never delay
    an email alert, and so either can be disabled independently.
    """
    log.info("Rule engine started (interval=%ds)", ALERT_RULE_INTERVAL_SECONDS)
    while True:
        try:
            summary = alert_engine.run_cycle()
            if summary.get("notified") or summary.get("errors"):
                log.info("Rule cycle: %s", summary)
        except Exception as exc:  # noqa: BLE001 - the loop must survive
            log.error("Unhandled error in rule engine: %s", exc)
        time.sleep(ALERT_RULE_INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# Grafana -> email relay
# ---------------------------------------------------------------------------
# Grafana's built-in `email` contact point cannot deliver from this host:
# outbound SMTP (25/465/587) is blocked by the cloud provider, so
# GF_SMTP_ENABLED is off.  Grafana therefore *posts* its notifications here and
# this service relays them through `mailer` (SendGrid over HTTPS/443, the only
# transport that actually leaves this machine).
#
# Caddy exposes /api/alerts/* publicly, so this route is guarded by a shared
# token and FAILS CLOSED: if GRAFANA_WEBHOOK_TOKEN is unset, nothing is accepted.

GRAFANA_WEBHOOK_TOKEN = os.environ.get("GRAFANA_WEBHOOK_TOKEN", "").strip()
# Comma-separated operator mailbox(es). Empty disables the relay.
OPS_ALERT_EMAIL_TO = os.environ.get("OPS_ALERT_EMAIL_TO", "")
# Reason: the endpoint is internet-facing; bound the work a caller can force.
MAX_WEBHOOK_BODY_BYTES = 512 * 1024
# Labels that are routing bookkeeping rather than information for the reader.
_WEBHOOK_SKIP_LABELS = {"team"}


def _ops_recipients() -> list[str]:
    """Parse OPS_ALERT_EMAIL_TO into a list of addresses."""
    return [addr.strip() for addr in OPS_ALERT_EMAIL_TO.split(",") if addr.strip()]


def _webhook_token_ok() -> bool:
    """Validate the shared secret in constant time.

    Accepts ``Authorization: Bearer <token>`` (what Grafana sends) or a
    ``?token=`` query parameter for manual curl testing.  An unset token on the
    server side rejects every request, so a misconfigured deployment cannot
    silently become an open relay.
    """
    if not GRAFANA_WEBHOOK_TOKEN:
        return False
    supplied = request.headers.get("Authorization", "").strip()
    if supplied.lower().startswith("bearer "):
        supplied = supplied[7:].strip()
    else:
        supplied = request.args.get("token", "")
    return hmac.compare_digest(supplied, GRAFANA_WEBHOOK_TOKEN)


def _format_alert_detail(alert: dict) -> tuple[str, dict]:
    """Return the readable body text plus the labels worth showing for one alert."""
    annotations = alert.get("annotations") or {}
    labels = alert.get("labels") or {}
    summary = (annotations.get("summary") or labels.get("alertname")
               or "Alert")
    lines = [summary]
    if annotations.get("description"):
        lines.append(annotations["description"])
    shown = {k: v for k, v in sorted(labels.items())
             if k not in _WEBHOOK_SKIP_LABELS}
    if shown:
        lines.append("Labels: " + ", ".join(f"{k}={v}" for k, v in shown.items()))
    values = alert.get("values") or {}
    if values:
        lines.append("Values: " + ", ".join(f"{k}={v}" for k, v in values.items()))
    return "\n".join(lines), shown


def _format_notification(payload: dict) -> tuple[str, str, str]:
    """Render a Grafana notification payload as ``(subject, text, html)``.

    One email per notification group (not per alert), so a rule that fires for
    twenty locations produces a single digest rather than twenty emails.
    """
    alerts = payload.get("alerts") or []
    firing = [a for a in alerts if str(a.get("status", "")).lower() == "firing"]
    resolved = [a for a in alerts if str(a.get("status", "")).lower() == "resolved"]
    state = str(payload.get("status") or ("firing" if firing else "resolved")).upper()

    names = {str((a.get("labels") or {}).get("alertname")) for a in alerts}
    names.discard("None")
    rule_names = sorted(names)
    if len(rule_names) == 1:
        subject = f"[Skywind] {state}: {rule_names[0]}"
        if len(firing) > 1:
            subject += f" ({len(firing)} locations)"
    else:
        subject = f"[Skywind] {state}: {len(firing)} alert(s)"

    external_url = (payload.get("externalURL") or "").rstrip("/")
    counts = f"{len(firing)} firing, {len(resolved)} resolved"

    text_parts = [
        "Skywind operations alert",
        "",
        f"Status: {state}",
        f"Detail: {counts}",
    ]
    if payload.get("title"):
        text_parts.append(f"Group: {payload['title']}")
    if external_url:
        text_parts.append(f"Grafana: {external_url}")

    rows = []
    for index, alert in enumerate(alerts, start=1):
        detail, shown = _format_alert_detail(alert)
        status = str(alert.get("status", "")).lower() or "unknown"
        text_parts += ["", f"{index}. [{status.upper()}]", detail]
        if alert.get("startsAt"):
            text_parts.append(f"Since: {alert['startsAt']}")
        link = alert.get("dashboardURL") or alert.get("panelURL") or ""
        if link:
            text_parts.append(f"Dashboard: {link}")
        rows.append({
            "status": status,
            "summary": (alert.get("annotations") or {}).get("summary")
                       or (alert.get("labels") or {}).get("alertname") or "Alert",
            "description": (alert.get("annotations") or {}).get("description", ""),
            "labels": ", ".join(f"{k}={v}" for k, v in (alert.get("labels") or {}).items()
                                 if k not in _WEBHOOK_SKIP_LABELS),
            "values": ", ".join(f"{k}={v}" for k, v in (alert.get("values") or {}).items()),
            "since": alert.get("startsAt", ""),
            "link": link,
        })

    reply_to = mailer.reply_to_address()
    footer = ("\n--\nSkywind Solutions - automated operations alert."
              + (f"\nReplies go to {reply_to}." if reply_to else ""))

    html_rows = "".join(
        "<tr>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>{_html.escape(r['status']).upper()}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;'>"
        f"<strong>{_html.escape(r['summary'])}</strong>"
        + (f"<br><span style='color:#555'>{_html.escape(r['description'])}</span>" if r["description"] else "")
        + (f"<br><span style='color:#777;font-size:12px'>{_html.escape(r['labels'])}</span>" if r["labels"] else "")
        + (f"<br><span style='color:#777;font-size:12px'>Values: {_html.escape(r['values'])}</span>" if r["values"] else "")
        + (f"<br><span style='color:#777;font-size:12px'>Since: {_html.escape(r['since'])}</span>" if r["since"] else "")
        + (f"<br><a href='{_html.escape(r['link'])}'>Open dashboard</a>" if r["link"] else "")
        + "</td></tr>"
        for r in rows
    )
    html_body = (
        f"<h2 style='margin:0 0 4px'>Skywind operations alert</h2>"
        f"<p style='margin:0 0 12px;color:#555'><strong>{_html.escape(state)}</strong>"
        f" &middot; {_html.escape(counts)}"
        + (f" &middot; <a href='{_html.escape(external_url)}'>Grafana</a>" if external_url else "")
        + "</p>"
        "<table style='border-collapse:collapse;font-family:sans-serif;font-size:14px'>"
        f"{html_rows}</table>"
        + (f"<p style='color:#777;font-size:12px;margin-top:16px'>Replies go to {_html.escape(reply_to)}.</p>" if reply_to else "")
    )
    return subject, "\n".join(text_parts) + footer, html_body


@app.route("/api/alerts/grafana-webhook", methods=["POST"])
def grafana_webhook():
    """Receive a Grafana notification and relay it as one SendGrid email."""
    if not _webhook_token_ok():
        log.warning("Rejected Grafana webhook: bad or missing token (client=%s)",
                    request.headers.get("X-Forwarded-For", request.remote_addr))
        return _error("Unauthorized", 401)

    length = request.content_length or 0
    if length > MAX_WEBHOOK_BODY_BYTES:
        return _error("Payload too large", 413)

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not payload.get("alerts"):
        log.warning("Grafana webhook with unusable payload: %.200r",
                    request.get_data(as_text=True)[:200])
        return _error("Expected a Grafana notification payload", 400)

    recipients = _ops_recipients()
    if not recipients:
        log.error("OPS_ALERT_EMAIL_TO is empty - cannot relay notification")
        return _error("No recipients configured", 500)

    subject, text_body, html_body = _format_notification(payload)
    ok, detail = mailer.deliver(
        recipients, subject, text_body, html_body,
        categories=["server-alert"],
    )
    if not ok:
        # Non-2xx makes Grafana retry and show the failure in its UI, which is
        # what we want: a silently dropped operations alert is worse than a
        # duplicate one.
        log.error("Grafana webhook relay FAILED for %r: %s", subject, detail)
        return _error(f"Relay failed: {detail}", 502)

    log.info("Grafana webhook relayed %r (%d alert(s)) to %d recipient(s)",
             subject, len(payload["alerts"]), len(recipients))
    return jsonify({"message": "relayed", "alerts": len(payload["alerts"]),
                    "recipients": len(recipients)})


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
# Gunicorn server hook — starts the background checker once per worker.

_checker_started = False

def start_background_checker():
    global _checker_started
    if not _checker_started:
        _checker_started = True
        checker = threading.Thread(target=alert_checker_loop, daemon=True)
        checker.start()
        log.info("Background alert checker thread started.")
        rules = threading.Thread(target=rule_engine_loop, daemon=True)
        rules.start()
        log.info("Background rule engine thread started.")


@app.before_request
def _ensure_checker():
    """Lazy-start the checker on first request (works under any WSGI server)."""
    start_background_checker()


if __name__ == "__main__":
    # Direct invocation fallback (dev only).
    start_background_checker()
    port = int(os.environ.get("ALERT_SERVICE_PORT", "8090"))
    log.info("Alert service starting on port %d (dev server)", port)
    app.run(host="0.0.0.0", port=port, debug=False)
