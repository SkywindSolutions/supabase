#!/usr/bin/env python3
"""Unit tests for alert_engine's decision logic (no database required).

Run:  python3 docker/tests/test_alert_engine.py

These cover the behaviour that determines whether a customer gets an email:
threshold comparison, the "one email per transition" rule, fingerprint stability
and the rendered content. Anything requiring SQL is exercised by the dry run
instead.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import alert_engine as engine  # noqa: E402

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


def rows(values: list[float], start: datetime | None = None) -> list[dict]:
    start = start or datetime.now(timezone.utc)
    return [{"ts": start + timedelta(hours=i), "value": v} for i, v in enumerate(values)]


RULE = {
    "id": 1,
    "group_id": "grp_charleston",
    "label": "Charleston low visibility — 6-hour heads-up",
    "contact_id": 1,
    "email": "mattdturner@gmail.com",
    "product": "visibility",
    "model": None,
    "locid": None,
    "metric": "probvis15",
    "comparator": "above",
    "threshold_value": 0.50,
    "lead_window_hours": 6,
    "cooldown_minutes": 360,
    "timezone": "America/New_York",
    "enabled": True,
}


def main() -> int:
    # --- threshold comparison ------------------------------------------------
    hit = engine.breaches(rows([0.1, 0.49, 0.5, 0.8]), "above", 0.50)
    check("above threshold is inclusive (0.50 fires)", len(hit) == 2, str(len(hit)))
    check("values below threshold ignored", all(float(r["value"]) >= 0.5 for r in hit))

    below = engine.breaches(rows([5.0, 1.4, 0.5]), "below", 1.5)
    check("below comparator works", [float(r["value"]) for r in below] == [1.4, 0.5])

    check("no breach when nothing qualifies", engine.breaches(rows([0.1, 0.2]), "above", 0.5) == [])

    # --- peak reporting ------------------------------------------------------
    check("peak is the max for 'above'", engine.peak_value(rows([0.2, 0.9, 0.4]), "above") == 0.9)
    check("peak is the min for 'below'", engine.peak_value(rows([0.2, 0.9, 0.4]), "below") == 0.2)
    check("peak of empty set is None", engine.peak_value([], "above") is None)

    # --- fingerprint stability ----------------------------------------------
    startdt = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)
    a = rows([0.7, 0.8], start=startdt)
    b = rows([0.7, 0.8], start=startdt)
    check("identical breach sets give the same fingerprint",
          engine.fingerprint(startdt, a) == engine.fingerprint(startdt, b))

    shifted = rows([0.7, 0.8], start=startdt + timedelta(hours=1))
    check("a different breach hour changes the fingerprint",
          engine.fingerprint(startdt, a) != engine.fingerprint(startdt, shifted))

    check("a different model run changes the fingerprint",
          engine.fingerprint(startdt, a) != engine.fingerprint(startdt + timedelta(hours=6), a))

    check("sub-hour precision is ignored (rolling window does not churn)",
          engine.fingerprint(startdt, rows([0.7], start=startdt + timedelta(minutes=5)))
          == engine.fingerprint(startdt, rows([0.7], start=startdt)))

    # --- model resolution ----------------------------------------------------
    check("rule model override wins",
          engine.resolve_model("grp_x", "visibility", "custom_model") == "custom_model")
    check("default_models.json is consulted for Charleston visibility",
          engine.resolve_model("grp_charleston", "visibility", None) in ("fog_1", "nbm_vis", "hrrr_vis"),
          engine.resolve_model("grp_charleston", "visibility", None))
    check("unknown group falls back per product",
          engine.resolve_model("grp_does_not_exist", "visibility", None) == "fog_1")

    # --- human phrasing ------------------------------------------------------
    phrase = engine.describe_rule(RULE)
    check("probability phrasing reads as a percentage",
          "50% or greater probability" in phrase and "1.5 nmi" in phrase, phrase)

    tide_rule = dict(RULE, product="tide", metric="tidemean", comparator="above",
                     threshold_value=3.0, label="tide")
    check("tide phrasing includes units", "3 ft" in engine.describe_rule(tide_rule))

    wind_rule = dict(RULE, product="wind", metric="windspdmean", comparator="above",
                     threshold_value=25.0, label="wind")
    check("wind phrasing includes knots", "25 kt" in engine.describe_rule(wind_rule))

    # --- rendering -----------------------------------------------------------
    findings = [
        {"locid": "8665530", "locname": "Charleston Harbor | Ravenel Bridge",
         "first_breach": datetime(2026, 11, 25, 9, 0, tzinfo=timezone.utc),
         "peak": 0.72, "fingerprint": "abc"},
        {"locid": "9990074", "locname": "Charleston Harbor Offshore | Racon Buoy",
         "first_breach": datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc),
         "peak": 0.61, "fingerprint": "def"},
    ]
    subject, text, html = engine.render(RULE, "Charleston Forecasts", findings)
    check("subject mentions the risk and window", "visibility below 1.5 nmi" in subject, subject)
    check("subject counts affected locations", subject.startswith("2 locations at risk"), subject)
    check("text lists every location", all(f["locname"] in text for f in findings))
    check("text reports peak as a percentage", "72%" in text)
    check("model and run time are NOT in the email body",
          "fog_1" not in text and "Model run" not in text and "fog_1" not in html
          and "Model run" not in html, text[-160:])
    check("html contains the location table", "<table" in html and "Ravenel Bridge" in html)

    quiet_subject, quiet_text, _ = engine.render(RULE, "Charleston Forecasts", [])
    check("quiet state says nothing meets the threshold",
          "No location currently meets this threshold" in quiet_text, quiet_text[:80])
    check("quiet subject is the plain heading", quiet_subject.startswith("Low visibility risk"))

    test_subject, test_text, test_html = engine.render(RULE, "Charleston Forecasts", findings,
                                                       test=True)
    check("test messages are clearly labelled in subject", test_subject.startswith("[TEST]"), test_subject)
    check("test messages are labelled in body", "TEST MESSAGE" in test_text and "TEST MESSAGE" in test_html)

    # --- timezone handling ---------------------------------------------------
    ts = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
    check("converts to the rule's timezone", "EST" in engine.format_local(ts, "America/New_York") or
          "EDT" in engine.format_local(ts, "America/New_York"),
          engine.format_local(ts, "America/New_York"))
    check("invalid timezone does not raise", bool(engine.format_local(ts, "Not/AZone")))

    # --- metric allow-list ---------------------------------------------------
    try:
        engine.fetch_window(None, "g", "fog_1", "l", "probvis15; DROP TABLE x", 6)
        check("SQL injection through metric is rejected", False, "no exception")
    except ValueError:
        check("SQL injection through metric is rejected", True)
    except Exception as exc:  # noqa: BLE001
        check("SQL injection through metric is rejected", isinstance(exc, ValueError), str(exc))

    print()
    if FAILURES:
        print(f"{len(FAILURES)} of {CHECKS} checks FAILED: {', '.join(FAILURES)}")
        return 1
    print(f"All {CHECKS} checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
