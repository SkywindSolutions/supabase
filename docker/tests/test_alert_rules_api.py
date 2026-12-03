#!/usr/bin/env python3
"""Integration tests for the alert-rule API (runs against the dev database).

Run:  POSTGRES_HOST=<db-ip> python3 docker/tests/test_alert_rules_api.py

Grafana session authentication is stubbed, so this exercises the real handlers,
validation and SQL without needing a browser. The script creates a temporary rule
and deletes it again, leaving no residue.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import alert_service  # noqa: E402
from alert_service import app  # noqa: E402

CHECKS = 0
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if condition:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}" + (f" — {detail}" if detail else ""))
        FAILURES.append(name)


def as_user(login: str, admin: bool = False) -> None:
    alert_service.authenticate_grafana_request = lambda: {
        "login": login,
        "isGrafanaAdmin": admin,
        "orgRole": "Admin" if admin else "Viewer",
    }


def main() -> int:
    client = app.test_client()

    # --- authentication / authorisation -------------------------------------
    alert_service.authenticate_grafana_request = lambda: None
    check("unauthenticated request is rejected",
          client.get("/api/alerts/rules").status_code == 401)

    as_user("charleston")  # a customer viewer
    check("customer login cannot list all rules",
          client.get("/api/alerts/rules").status_code == 403)
    check("customer login cannot see form options",
          client.get("/api/alerts/rules/options").status_code == 403)
    check("customer login cannot create a rule",
          client.post("/api/alerts/rules", json={}).status_code == 403)

    as_user("matt")
    opts = client.get("/api/alerts/rules/options")
    check("matt can read form options", opts.status_code == 200)
    options = opts.get_json()
    check("options include groups", len(options["groups"]) > 0)
    check("options include the visibility probability metric",
          any(m["metric"] == "probvis15" for m in options["metrics"]))
    check("options expose the resolved model per group",
          "grp_charleston" in options["defaults"]
          and options["defaults"]["grp_charleston"]["visibility"])

    # --- cross-group visibility --------------------------------------------
    listing = client.get("/api/alerts/rules")
    check("matt can list rules", listing.status_code == 200)
    rules = listing.get_json()
    check("listing returns rules from other groups too",
          any(r["group_id"] == "grp_charleston" for r in rules), str(len(rules)))
    seeded = next((r for r in rules if r["group_id"] == "grp_charleston"), None)
    check("listing includes the recipient address", bool(seeded and seeded["email"]))
    check("listing includes firing count", seeded is not None and "firing_count" in seeded)

    # --- validation ---------------------------------------------------------
    bad = client.post("/api/alerts/rules", json={
        "group_id": "grp_charleston", "label": "x", "email": "a@b.co",
        "metric": "probvis15", "comparator": "above",
        "threshold_value": 0.5, "lead_window_hours": 6})
    check("short label rejected", bad.status_code == 400, bad.get_json())

    bad = client.post("/api/alerts/rules", json={
        "group_id": "grp_charleston", "label": "Bad metric rule",
        "email": "a@b.co", "metric": "tidemean; DROP TABLE forecast_data",
        "comparator": "above", "threshold_value": 1, "lead_window_hours": 6})
    check("unknown metric rejected", bad.status_code == 400, bad.get_json())

    bad = client.post("/api/alerts/rules", json={
        "group_id": "grp_charleston", "label": "Percent mistake",
        "email": "a@b.co", "metric": "probvis15", "comparator": "above",
        "threshold_value": 50, "lead_window_hours": 6})
    check("probability entered as 50 (not 0.5) is rejected",
          bad.status_code == 400, bad.get_json())

    bad = client.post("/api/alerts/rules", json={
        "group_id": "grp_charleston", "label": "Bad window",
        "email": "a@b.co", "metric": "vismean", "comparator": "below",
        "threshold_value": 1.5, "lead_window_hours": 500})
    check("lead window above 168h rejected", bad.status_code == 400)

    bad = client.post("/api/alerts/rules", json={
        "group_id": "grp_no_such_group", "label": "Unknown group",
        "email": "a@b.co", "metric": "vismean", "comparator": "below",
        "threshold_value": 1.5, "lead_window_hours": 6})
    check("unknown group rejected", bad.status_code == 400, bad.get_json())

    # --- create / update / delete ------------------------------------------
    payload = {
        "group_id": "grp_charleston",
        "label": "TEST — API round trip",
        "email": "api-test@example.com",
        "metric": "probvis15",
        "comparator": "above",
        "threshold_value": 0.6,
        "lead_window_hours": 12,
        "cooldown_minutes": 120,
        "timezone": "America/New_York",
    }
    created = client.post("/api/alerts/rules", json=payload)
    check("valid rule created", created.status_code == 201, created.get_json())
    rule_id = (created.get_json() or {}).get("id")

    if rule_id:
        check("duplicate label is rejected",
              client.post("/api/alerts/rules", json=payload).status_code == 409,
              "expected 409")

        updated = client.put(f"/api/alerts/rules/{rule_id}", json={"enabled": False})
        check("rule can be disabled", updated.status_code == 200)

        row = next((r for r in client.get("/api/alerts/rules").get_json()
                    if r["id"] == rule_id), None)
        check("disabled state persisted", row is not None and row["enabled"] is False)

        retarget = client.put(f"/api/alerts/rules/{rule_id}",
                              json={"email": "api-test2@example.com"})
        check("recipient can be changed", retarget.status_code == 200)
        row = next((r for r in client.get("/api/alerts/rules").get_json()
                    if r["id"] == rule_id), None)
        check("new recipient appears in listing",
              row is not None and row["email"] == "api-test2@example.com")

        deleted = client.delete(f"/api/alerts/rules/{rule_id}")
        check("rule deleted", deleted.status_code == 200)
        check("deleted rule is gone",
              all(r["id"] != rule_id for r in client.get("/api/alerts/rules").get_json()))
        check("deleting again returns 404",
              client.delete(f"/api/alerts/rules/{rule_id}").status_code == 404)

    # --- admin account has the same cross-group access ---------------------
    as_user("admin", admin=True)
    admin_rules = client.get("/api/alerts/rules")
    check("admin account can list all rules", admin_rules.status_code == 200)
    check("admin sees the same rule count as matt",
          len(admin_rules.get_json()) == len(rules))

    print()
    if FAILURES:
        print(f"{len(FAILURES)} of {CHECKS} checks FAILED: {', '.join(FAILURES)}")
        return 1
    print(f"All {CHECKS} checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
