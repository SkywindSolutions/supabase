#!/usr/bin/env python3
"""Tests for the Grafana -> SendGrid webhook relay (offline, no DB, no network).

Run:  python3 docker/tests/test_grafana_webhook.py

Grafana's own `email` contact point cannot deliver from this host (outbound SMTP
is blocked), so it POSTs notifications to /api/alerts/grafana-webhook and the
alerts service emails them.  These checks pin the two things that can silently
break that bridge:

  1. the token gate fails CLOSED, and
  2. the rendered email actually names every stale site in one message.
"""

from __future__ import annotations

import json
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


def webhook_payload(status: str = "firing") -> dict:
    """Two stale sites plus one resolved site, shaped like a Grafana webhook."""
    return {
        "receiver": "admin-webhook",
        "status": status,
        "externalURL": "https://dashboard.skywindsolutions.com/grafana",
        "title": "[FIRING:2] Forecast data stale for location",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "Forecast data stale for location",
                    "metric": "grp_gator / Gator Dredge [tide / tide_nbm]",
                    "severity": "critical",
                    "team": "infra",
                },
                "annotations": {
                    "summary": "Forecast data has not refreshed for a site",
                    "description": "grp_gator / Gator Dredge [tide / tide_nbm] has not received a new forecast in more than 6 hours.",
                },
                "values": {"B": 7.25},
                "startsAt": "2026-11-24T18:00:00Z",
                "dashboardURL": "https://dashboard.example/grafana/d/x",
            },
            {
                "status": "firing",
                "labels": {
                    "alertname": "Forecast data stale for location",
                    "metric": "grp_ssamarine / Victoria Harbor [wind / tide_nbm]",
                    "severity": "critical",
                    "team": "infra",
                },
                "annotations": {
                    "summary": "Forecast data has not refreshed for a site",
                    "description": "grp_ssamarine / Victoria Harbor [wind / tide_nbm] has not received a new forecast in more than 6 hours.",
                },
                "values": {"B": 9.5},
                "startsAt": "2026-11-24T18:00:00Z",
            },
            {
                "status": "resolved",
                "labels": {
                    "alertname": "Forecast data stale for location",
                    "metric": "grp_hertz / Tampa Airport Maintenance Facility [wind / wind_nbm]",
                    "severity": "critical",
                    "team": "infra",
                },
                "annotations": {"summary": "Forecast data has not refreshed for a site"},
                "values": {"B": 0.4},
                "startsAt": "2026-11-24T12:00:00Z",
            },
        ],
    }


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

subject, text, html = alert_service._format_notification(webhook_payload())

check("subject marks the state as FIRING", "FIRING" in subject, subject)
check("subject names the rule once, not the payload title",
      "Forecast data stale" in subject and subject.count("Forecast") == 1, subject)
check("subject counts the firing sites", "(2 locations)" in subject, subject)

check("text body reports both counts",
      "2 firing, 1 resolved" in text, text[:400])
check("text body names the first stale site", "Gator Dredge" in text)
check("text body names the second stale site", "Victoria Harbor" in text)
check("text body marks the resolved site", "RESOLVED" in text)
check("text body includes the observed value", "7.25" in text)
check("text body links to Grafana",
      "https://dashboard.skywindsolutions.com/grafana" in text)
check("text body keeps routing labels out of the reader's way",
      "team=infra" not in text)
check("text body keeps the site label", "tide_nbm" in text)

check("html body names both stale sites",
      "Gator Dredge" in html and "Victoria Harbor" in html)
check("html body is a table", html.count("<tr>") == 3, str(html.count("<tr>")))
check("html escapes angle brackets from labels",
      "<script>" not in alert_service._format_notification({
          "status": "firing",
          "alerts": [{
              "status": "firing",
              "labels": {"alertname": "x<script>", "team": "infra"},
              "annotations": {"summary": "<script>alert(1)</script>"},
          }],
      })[2])

# A resolved-only payload must not be labelled FIRING.
resolved_subject, resolved_text, _ = alert_service._format_notification(
    {"status": "resolved", "alerts": [
        {"status": "resolved", "labels": {"alertname": "CPU usage above 75%",
                                          "team": "infra"},
         "annotations": {"summary": "CPU usage is above 75%"}}]})
check("resolved-only payload says RESOLVED", "RESOLVED" in resolved_subject,
      resolved_subject)
check("resolved-only payload reports 0 firing", "0 firing, 1 resolved" in resolved_text,
      resolved_text[:200])

# ---------------------------------------------------------------------------
# Endpoint: token gate fails closed
# ---------------------------------------------------------------------------

client = app.test_client()

alert_service.GRAFANA_WEBHOOK_TOKEN = ""
resp = client.post("/api/alerts/grafana-webhook", json=webhook_payload())
check("unset server token rejects every request (fail closed)", resp.status_code == 401,
      str(resp.status_code))

alert_service.GRAFANA_WEBHOOK_TOKEN = "s3cret"
resp = client.post("/api/alerts/grafana-webhook", json=webhook_payload())
check("missing Authorization is rejected", resp.status_code == 401, str(resp.status_code))

resp = client.post("/api/alerts/grafana-webhook", json=webhook_payload(),
                   headers={"Authorization": "Bearer wrong"})
check("wrong token is rejected", resp.status_code == 401, str(resp.status_code))

resp = client.post("/api/alerts/grafana-webhook", json=webhook_payload(),
                   headers={"Authorization": "Bearer s3cret"})
check("correct token passes the gate and reaches the recipient check",
      resp.status_code == 500, str(resp.status_code))

# ---------------------------------------------------------------------------
# Endpoint: happy path with the mailer stubbed (no SendGrid call)
# ---------------------------------------------------------------------------

sent: list[dict] = []


def fake_deliver(recipients, subject, text_body, html_body=None, **kwargs):
    sent.append({"to": recipients, "subject": subject, "text": text_body,
                 "html": html_body, "categories": kwargs.get("categories")})
    return True, "stubbed"


real_deliver = alert_service.mailer.deliver
alert_service.mailer.deliver = fake_deliver
alert_service.OPS_ALERT_EMAIL_TO = "mattdturner@gmail.com, ops@example.com"
try:
    resp = client.post("/api/alerts/grafana-webhook",
                       data=json.dumps(webhook_payload()),
                       content_type="application/json",
                       headers={"Authorization": "Bearer s3cret"})
    check("valid notification returns 200", resp.status_code == 200, resp.get_data(as_text=True))
    check("exactly one digest email is sent", len(sent) == 1, str(len(sent)))
    check("email goes to every configured recipient",
          sent and sent[0]["to"] == ["mattdturner@gmail.com", "ops@example.com"],
          str(sent and sent[0]["to"]))
    check("email carries an html part", bool(sent and sent[0]["html"]))
    check("email is tagged for the ops category",
          sent and sent[0]["categories"] == ["server-alert"],
          str(sent and sent[0]["categories"]))

    sent.clear()
    resp = client.post("/api/alerts/grafana-webhook", data="not json",
                       content_type="application/json",
                       headers={"Authorization": "Bearer s3cret"})
    check("non-JSON body is rejected with 400", resp.status_code == 400, str(resp.status_code))
    check("rejected body sends no email", not sent, str(len(sent)))

    sent.clear()

    def failing_deliver(*args, **kwargs):
        return False, "500 provider exploded"

    alert_service.mailer.deliver = failing_deliver
    resp = client.post("/api/alerts/grafana-webhook", json=webhook_payload(),
                       headers={"Authorization": "Bearer s3cret"})
    check("delivery failure returns 502 so Grafana retries",
          resp.status_code == 502, str(resp.status_code))
finally:
    alert_service.mailer.deliver = real_deliver
    alert_service.OPS_ALERT_EMAIL_TO = ""

print()
if FAILURES:
    print(f"{len(FAILURES)} of {CHECKS} checks FAILED: {', '.join(FAILURES)}")
    raise SystemExit(1)
print(f"All {CHECKS} checks passed.")
