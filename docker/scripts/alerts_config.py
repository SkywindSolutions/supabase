#!/usr/bin/env python3
"""Manage email alert rules from the command line.

The Grafana "Alert Settings" modal still drives SMS subscriptions; this CLI is
the interim configuration surface for the email rules added in
`db/migrations/20261124000001_email_alert_rules.sql`. It is intentionally
explicit and boring so a rule can be created, inspected and disabled without a
UI, and so the same operations can be lifted into API endpoints later.

Commands
--------
    python3 alerts_config.py list
    python3 alerts_config.py contacts
    python3 alerts_config.py add-rule --group grp_charleston \
        --label "Charleston low visibility — 6-hour heads-up" \
        --email mattdturner@gmail.com --metric probvis15 --comparator above \
        --threshold 0.50 --window-hours 6
    python3 alerts_config.py disable --rule 1
    python3 alerts_config.py enable  --rule 1
    python3 alerts_config.py add-contact --group grp_charleston --email someone@example.com

Thresholds are CANONICAL: probability metrics take a 0..1 fraction (0.5 = 50%),
tide is ft, wind is kt, visibility is nmi.
"""

from __future__ import annotations

import argparse
import sys

import alert_engine as engine


def _require_known_metric(metric: str) -> None:
    if metric not in engine.ALLOWED_METRICS:
        allowed = ", ".join(sorted(engine.ALLOWED_METRICS))
        raise SystemExit(f"unknown metric {metric!r}; choose one of: {allowed}")


def cmd_contacts(args: argparse.Namespace) -> int:
    conn = engine.get_db()
    try:
        rows = engine.db_rows(conn, """
            SELECT c.id, c.group_id, c.email, c.display_name, c.is_active,
                   c.bounce_state, c.verified_at,
                   (SELECT count(*) FROM public.alert_rules r WHERE r.contact_id = c.id) AS rules
            FROM public.alert_contacts c ORDER BY c.group_id, c.email
        """)
        for r in rows:
            print(f"{r['id']:>3}  {r['group_id']:<18} {r['email']:<32} "
                  f"active={r['is_active']!s:<5} bounce={r['bounce_state']:<9} "
                  f"verified={r['verified_at'] or '-'} rules={r['rules']}")
        if not rows:
            print("(no contacts)")
    finally:
        conn.close()
    return 0


def cmd_add_contact(args: argparse.Namespace) -> int:
    conn = engine.get_db()
    try:
        engine.db_exec(conn, """
            INSERT INTO public.alert_contacts (group_id, email, display_name, is_active)
            VALUES (%s, %s, %s, TRUE)
            ON CONFLICT (group_id, lower(email)) DO UPDATE
                SET is_active = TRUE, updated_at = NOW()
        """, (args.group, args.email, args.name))
        print(f"contact ready: {args.email} in {args.group}")
    finally:
        conn.close()
    return 0


def cmd_add_rule(args: argparse.Namespace) -> int:
    _require_known_metric(args.metric)
    if args.comparator not in ("above", "below"):
        raise SystemExit("comparator must be 'above' or 'below'")
    if not 1 <= args.window_hours <= 168:
        raise SystemExit("window-hours must be between 1 and 168")

    conn = engine.get_db()
    try:
        contact = engine.db_rows(conn, """
            SELECT id FROM public.alert_contacts
            WHERE group_id = %s AND lower(email) = lower(%s)
        """, (args.group, args.email))
        if not contact:
            raise SystemExit(f"no contact {args.email} for {args.group}; "
                             f"run add-contact first")
        engine.db_exec(conn, """
            INSERT INTO public.alert_rules (
                group_id, label, contact_id, product, model, locid,
                metric, comparator, threshold_value, lead_window_hours,
                cooldown_minutes, timezone, enabled)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)
            ON CONFLICT (group_id, label) DO NOTHING
        """, (args.group, args.label, contact[0]["id"], args.product, args.model,
              args.locid, args.metric, args.comparator, args.threshold,
              args.window_hours, args.cooldown, args.timezone))
        print(f"rule ready: {args.label}  ({args.group})")
    finally:
        conn.close()
    return 0


def cmd_set_enabled(args: argparse.Namespace, enabled: bool) -> int:
    conn = engine.get_db()
    try:
        engine.db_exec(conn, "UPDATE public.alert_rules SET enabled = %s, updated_at = NOW() "
                             "WHERE id = %s", (enabled, args.rule))
        state = "enabled" if enabled else "disabled"
        print(f"rule {args.rule} {state}")
    finally:
        conn.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure forecast email alert rules.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="rules and current state").set_defaults(func=lambda a: engine.list_rules())
    sub.add_parser("contacts", help="recipients").set_defaults(func=cmd_contacts)

    p = sub.add_parser("add-contact", help="add or reactivate a recipient")
    p.add_argument("--group", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--name", default=None)
    p.set_defaults(func=cmd_add_contact)

    p = sub.add_parser("add-rule", help="create a rule (idempotent by label)")
    p.add_argument("--group", required=True)
    p.add_argument("--label", required=True)
    p.add_argument("--email", required=True, help="existing contact email")
    p.add_argument("--product", default="visibility",
                   choices=["visibility", "tide", "wind", "freshness"])
    p.add_argument("--metric", required=True, help="e.g. probvis15, tidemean, windspdmean")
    p.add_argument("--comparator", default="above", choices=["above", "below"])
    p.add_argument("--threshold", type=float, required=True,
                   help="canonical units: 0.5 = 50%% probability, ft, kt, nmi")
    p.add_argument("--window-hours", type=int, default=6)
    p.add_argument("--cooldown", type=int, default=360, help="minutes")
    p.add_argument("--timezone", default="America/New_York")
    p.add_argument("--model", default=None, help="override; default from default_models.json")
    p.add_argument("--locid", default=None, help="single location; omit for all in group")
    p.set_defaults(func=cmd_add_rule)

    p = sub.add_parser("enable", help="enable a rule")
    p.add_argument("--rule", type=int, required=True)
    p.set_defaults(func=lambda a: cmd_set_enabled(a, True))

    p = sub.add_parser("disable", help="disable a rule")
    p.add_argument("--rule", type=int, required=True)
    p.set_defaults(func=lambda a: cmd_set_enabled(a, False))

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
