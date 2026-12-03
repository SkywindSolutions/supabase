#!/usr/bin/env python3
"""Unit tests for the alert-service mailer (pure payload logic + config).

Run:  python3 docker/tests/test_mailer.py
No third-party dependencies; exits non-zero on failure.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import mailer  # noqa: E402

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


def with_env(**values):
    """Context-ish helper that sets env vars and returns a restore callable."""
    saved = {k: os.environ.get(k) for k in values}
    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    def restore() -> None:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    return restore


def main() -> int:
    reset = with_env(
        ALERT_EMAIL_FROM="skywindsolutionsalerts@gmail.com",
        ALERT_SMTP_FROM_ADDRESS=None,
        ALERT_EMAIL_FROM_NAME="Skywind Forecast Alerts",
        ALERT_EMAIL_REPLY_TO="bonnie@skywindsolutions.com",
        MAIL_TRANSPORT=None,
        SENDGRID_API_KEY=None,
        ALERT_SMTP_USER=None,
        ALERT_SMTP_PASSWORD=None,
        SENDGRID_SANDBOX=None,
    )
    try:
        # --- from/reply-to wiring -------------------------------------------
        check("from address resolves", mailer.from_address() == "skywindsolutionsalerts@gmail.com")
        check("reply-to resolves", mailer.reply_to_address() == "bonnie@skywindsolutions.com")
        check("transport falls back to log with no credentials",
              mailer.transport() == "log", mailer.transport())

        # --- payload shape --------------------------------------------------
        payload = mailer.build_sendgrid_payload(
            ["a@example.com"], "Subject line", "plain body", "<p>html</p>"
        )
        check("from uses configured address",
              payload["from"]["email"] == "skywindsolutionsalerts@gmail.com")
        check("from takes the configured display name",
              payload["from"]["name"] == "Skywind Forecast Alerts")
        check("reply_to is set", payload.get("reply_to") == {"email": "bonnie@skywindsolutions.com"})
        check("one personalization per recipient", len(payload["personalizations"]) == 1)
        check("recipient addressed",
              payload["personalizations"][0]["to"][0]["email"] == "a@example.com")
        check("content is text first then html",
              [c["type"] for c in payload["content"]] == ["text/plain", "text/html"])
        check("open tracking disabled", payload["tracking_settings"]["open_tracking"]["enable"] is False)
        check("click tracking disabled",
              payload["tracking_settings"]["click_tracking"]["enable"] is False
              and payload["tracking_settings"]["click_tracking"]["enable_text"] is False)
        check("no sandbox by default", "mail_settings" not in payload)

        # --- multiple recipients stay private -------------------------------
        multi = mailer.build_sendgrid_payload(
            ["a@example.com", "b@example.com"], "S", "body"
        )
        tos = [p["to"][0]["email"] for p in multi["personalizations"]]
        check("multiple recipients get separate personalizations",
              tos == ["a@example.com", "b@example.com"], str(tos))
        check("multi-recipient payload hides recipients from each other",
              all(len(p["to"]) == 1 for p in multi["personalizations"]))

        # --- optional bits --------------------------------------------------
        hdr = mailer.build_sendgrid_payload(
            ["a@example.com"], "S", "body",
            headers={"List-Unsubscribe": "<https://x/u?t=1>"},
            categories=["forecast-alert"],
        )
        check("custom headers passed through",
              hdr["headers"]["List-Unsubscribe"] == "<https://x/u?t=1>")
        check("categories passed through", hdr["categories"] == ["forecast-alert"])

        sandboxed = mailer.build_sendgrid_payload(
            ["a@example.com"], "S", "body", sandbox=True
        )
        check("sandbox mode flag set",
              sandboxed["mail_settings"]["sandbox_mode"]["enable"] is True)

        # --- validation -----------------------------------------------------
        for label, args in (
            ("empty recipient list rejected", ([], "S", "b")),
            ("invalid recipient rejected", (["not-an-email"], "S", "b")),
        ):
            try:
                mailer.build_sendgrid_payload(*args)
                check(label, False, "no exception raised")
            except ValueError:
                check(label, True)

        restore_empty = with_env(ALERT_EMAIL_FROM=None, ALERT_SMTP_FROM_ADDRESS=None)
        try:
            try:
                mailer.build_sendgrid_payload(["a@example.com"], "S", "b")
                check("missing sender rejected", False, "no exception raised")
            except ValueError:
                check("missing sender rejected", True)
        finally:
            restore_empty()

        # --- transport selection --------------------------------------------
        restore_sg = with_env(SENDGRID_API_KEY="SG.abc123def456")
        try:
            check("sendgrid selected when API key present",
                  mailer.transport() == "sendgrid", mailer.transport())
        finally:
            restore_sg()

        restore_smtp = with_env(
            SENDGRID_API_KEY=None,
            ALERT_SMTP_USER="skywindsolutionsalerts@gmail.com",
            ALERT_SMTP_PASSWORD="abcd efgh ijkl mnop",
        )
        try:
            check("smtp selected when only SMTP creds present",
                  mailer.transport() == "smtp", mailer.transport())
        finally:
            restore_smtp()

        restore_explicit = with_env(
            MAIL_TRANSPORT="log", SENDGRID_API_KEY="SG.key"
        )
        try:
            check("explicit MAIL_TRANSPORT overrides detection",
                  mailer.transport() == "log", mailer.transport())
        finally:
            restore_explicit()

        # --- credential masking ---------------------------------------------
        check("short secrets fully masked", mailer.mask("abc") == "***")
        check("long secrets keep only last 4",
              mailer.mask("SG.abcdefghijklmnop1234").endswith("1234")
              and "abcdefghij" not in mailer.mask("SG.abcdefghijklmnop1234"))
        check("unset secret reported", mailer.mask("") == "(unset)")

        # --- provider error translation --------------------------------------
        hint_403 = mailer._explain_sendgrid_error(403, "Sender Identity not verified")
        check("403 explains sender verification", "Sender" in hint_403, hint_403)
        hint_401 = mailer._explain_sendgrid_error(401, "bad key")
        check("401 explains API key problem", "API key" in hint_401, hint_401)

        # --- log transport never delivers ------------------------------------
        ok, detail = mailer.deliver(["a@example.com"], "Subject", "body")
        check("log transport reports success without sending", ok and "logged" in detail, detail)

        # --- sendgrid transport without a key fails cleanly ------------------
        restore_nokey = with_env(MAIL_TRANSPORT="sendgrid", SENDGRID_API_KEY=None)
        try:
            ok, detail = mailer.deliver(["a@example.com"], "Subject", "body")
            check("sendgrid without API key fails with a clear message",
                  (not ok) and "SENDGRID_API_KEY" in detail, detail)
        finally:
            restore_nokey()
    finally:
        reset()

    print()
    if FAILURES:
        print(f"{len(FAILURES)} of {CHECKS} checks FAILED: {', '.join(FAILURES)}")
        return 1
    print(f"All {CHECKS} checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
