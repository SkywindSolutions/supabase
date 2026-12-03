#!/usr/bin/env python3
"""Send one test email through the alert service's configured transport.

This is the acceptance check for Phase 0 of the email-alert work: it proves the
credential, the verified sender identity and the network path in one command,
without deploying anything.

    python3 scripts/send_test_email.py                       # uses .env
    python3 scripts/send_test_email.py --to you@example.com
    python3 scripts/send_test_email.py --sandbox             # SendGrid validates, delivers nothing
    python3 scripts/send_test_email.py --transport log       # show config, send nothing

Environment (loaded from ``docker/.env`` when present, real env wins):

    MAIL_TRANSPORT        sendgrid | smtp | log   (auto-detected when unset)
    SENDGRID_API_KEY      SendGrid API key, 'Mail Send' permission
    SENDGRID_SANDBOX      true to validate without delivering
    ALERT_EMAIL_FROM      sender address (falls back to ALERT_SMTP_FROM_ADDRESS)
    ALERT_EMAIL_FROM_NAME display name
    ALERT_EMAIL_REPLY_TO  where customer replies should go

Exit codes: 0 = accepted by the provider, 1 = failed (reason printed).
The API key is never printed; only its last four characters.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mailer  # noqa: E402

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def load_env_file(path: Path) -> list[str]:
    """Populate os.environ from a .env file without overriding real env vars.

    Deliberately minimal — no quotes handling beyond stripping, no export
    prefix, no variable expansion — because the file is machine-written.
    """
    if not path.is_file():
        return []
    loaded: list[str] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def main() -> int:
    parser = argparse.ArgumentParser(description="Send a test email via the alert service mailer.")
    parser.add_argument("--to", default="", help="recipient (default: ALERT_EMAIL_REPLY_TO)")
    parser.add_argument("--transport", default="", choices=["", "sendgrid", "smtp", "log"])
    parser.add_argument("--sandbox", action="store_true",
                        help="SendGrid sandbox mode: validate the request, deliver nothing")
    parser.add_argument("--env-file", default=str(ENV_FILE), help="path to .env")
    args = parser.parse_args()

    loaded = load_env_file(Path(args.env_file))
    if args.transport:
        os.environ["MAIL_TRANSPORT"] = args.transport
    if args.sandbox:
        os.environ["SENDGRID_SANDBOX"] = "true"

    recipient = args.to or mailer.reply_to_address()
    if not recipient:
        print("ERROR: no recipient. Pass --to <address> or set ALERT_EMAIL_REPLY_TO.")
        return 1

    active = mailer.transport()
    print("Email path check")
    print(f"  env file      : {args.env_file} ({len(loaded)} vars loaded)") 
    print(f"  transport     : {active}")
    print(f"  from          : {mailer.from_address() or '(unset)'}")
    print(f"  from name     : {mailer.from_name()}")
    print(f"  reply-to      : {mailer.reply_to_address() or '(unset)'}")
    print(f"  recipient     : {recipient}")
    if active == "sendgrid":
        print(f"  sendgrid key  : {mailer.mask(os.environ.get('SENDGRID_API_KEY', ''))}")
        print(f"  sandbox       : {os.environ.get('SENDGRID_SANDBOX', 'false')}")
    if active == "smtp":
        print(f"  smtp host     : {os.environ.get('ALERT_SMTP_HOST', 'smtp.gmail.com')}:"
              f"{os.environ.get('ALERT_SMTP_PORT', '587')}")
        print(f"  smtp password : {mailer.mask(os.environ.get('ALERT_SMTP_PASSWORD', ''))}")
    print()

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    subject = "[Skywind] Email delivery test"
    text = (
        "This is a delivery test from the Skywind forecast alert service.\n\n"
        f"Sent:      {stamp}\n"
        f"Transport: {active}\n"
        f"From:      {mailer.from_address() or '(unset)'}\n"
        f"Reply-To:  {mailer.reply_to_address() or '(unset)'}\n\n"
        "If you received this in your Inbox (not Spam), outbound email works and\n"
        "the sender identity is verified. Replies to this address go to the Reply-To\n"
        "address above, not back to the automated account.\n"
    )
    html = (
        "<html><body style=\"font-family:-apple-system,Segoe UI,Roboto,sans-serif;"
        "max-width:560px;margin:24px auto;color:#222\">"
        "<h2 style=\"font-size:18px\">Email delivery test</h2>"
        "<p>This is a delivery test from the Skywind forecast alert service.</p>"
        "<table cellpadding=\"6\" style=\"border-collapse:collapse;font-size:14px\">"
        f"<tr><td><b>Sent</b></td><td>{stamp}</td></tr>"
        f"<tr><td><b>Transport</b></td><td>{active}</td></tr>"
        f"<tr><td><b>From</b></td><td>{mailer.from_address() or '(unset)'}</td></tr>"
        f"<tr><td><b>Reply-To</b></td><td>{mailer.reply_to_address() or '(unset)'}</td></tr>"
        "</table>"
        "<p style=\"font-size:13px;color:#555\">Replies go to the Reply-To address above, "
        "not back to the automated sending account.</p>"
        "</body></html>"
    )

    ok, detail = mailer.deliver(
        recipient, subject, text, html, categories=["delivery-test"]
    )

    print(f"RESULT: {'OK' if ok else 'FAILED'} — {detail}")
    if ok and active != "log":
        print("Confirm it landed in the Inbox, not Spam, before relying on it.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
