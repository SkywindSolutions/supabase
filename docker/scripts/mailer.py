#!/usr/bin/env python3
"""Email delivery for the alert service.

One entry point, three interchangeable transports, chosen by ``MAIL_TRANSPORT``:

* ``sendgrid`` — HTTPS JSON API on port **443**. This is the default because
  outbound SMTP (25/465/587) is blocked from our host by the cloud provider.
* ``smtp``     — classic SMTP submission with STARTTLS / implicit TLS. Kept so
  the service works if the egress block is ever lifted.
* ``log``      — writes recipient/subject to the log and sends nothing. Used for
  tests and for a safe rollout before credentials exist.

Usage::

    from mailer import send_email
    ok = send_email("ops@example.com", "Subject", "plain text")

Design notes
------------
* **stdlib only.** ``urllib.request`` does the HTTPS call, exactly like the
  existing Twilio integration, so ``requirements-alerts.txt`` stays at three
  packages and the container stays small.
* **Secrets are never logged.** Only a masked suffix of the API key is ever
  printed, and error bodies are truncated.
* **Provider errors are translated.** SendGrid answers 401/403 for the two
  failures that actually happen in practice (bad key, unverified sender); those
  are mapped to plain-English causes because the raw JSON is opaque.
* **Tracking is disabled.** No open pixel and no click rewriting: these are
  transactional alerts, and tracking hurts deliverability and privacy.
"""

from __future__ import annotations

import json
import logging
import os
import re
import smtplib
import ssl
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from typing import Iterable, Sequence

log = logging.getLogger("alert_service.mailer")

SENDGRID_ENDPOINT = "https://api.sendgrid.com/v3/mail/send"

# Reason: deliberately loose — the SMTP/API provider is the real authority on
# address validity, and over-strict regexes reject legitimate addresses.
ADDRESS_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

FREEMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com",
    "live.com", "aol.com", "icloud.com", "protonmail.com", "gmx.com",
}

_TRANSPORTS = ("sendgrid", "smtp", "log")
_free_mail_warned = False


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def from_address() -> str:
    """Sender address, shared by every transport.

    ``ALERT_EMAIL_FROM`` is the transport-agnostic name; ``ALERT_SMTP_FROM_ADDRESS``
    is still read as a fallback because it predates the SendGrid path and is
    present in existing ``.env`` files.
    """
    return _env("ALERT_EMAIL_FROM") or _env("ALERT_SMTP_FROM_ADDRESS")


def from_name() -> str:
    return _env("ALERT_EMAIL_FROM_NAME") or _env("ALERT_SMTP_FROM_NAME",
                                                 "Skywind Forecast Alerts")


def reply_to_address() -> str:
    return _env("ALERT_EMAIL_REPLY_TO")


def transport() -> str:
    """Resolve the active transport.

    Explicit ``MAIL_TRANSPORT`` wins. Otherwise infer from whatever is
    configured, so an existing SMTP setup keeps working without new settings.
    """
    explicit = _env("MAIL_TRANSPORT").lower()
    if explicit in _TRANSPORTS:
        return explicit
    if explicit:
        log.warning("Unknown MAIL_TRANSPORT=%r, falling back to auto-detect", explicit)

    if _env("SENDGRID_API_KEY"):
        return "sendgrid"
    if _env("ALERT_SMTP_USER") and _env("ALERT_SMTP_PASSWORD"):
        return "smtp"
    return "log"


def mask(secret: str) -> str:
    """Show only the last 4 characters of a credential, for safe logging."""
    if not secret:
        return "(unset)"
    return "***" if len(secret) <= 8 else f"***{secret[-4:]}"


def _warn_if_freemail(addr: str) -> None:
    """Warn once that a free-mail From address cannot be DKIM-aligned.

    The provider signs with its own domain, so DMARC alignment on gmail.com etc.
    fails. Mail is still accepted (gmail.com publishes p=none) but spam risk is
    higher than sending from our own verified domain.
    """
    global _free_mail_warned
    if _free_mail_warned or "@" not in addr:
        return
    domain = addr.rsplit("@", 1)[1].lower()
    if domain in FREEMAIL_DOMAINS:
        _free_mail_warned = True
        log.info(
            "Sending as %s (free-mail domain): DKIM alignment with the From domain "
            "will fail, so deliverability depends on provider reputation. Verify "
            "skywindsolutions.com at the provider and send as alerts@ to fix this.",
            domain,
        )


# ---------------------------------------------------------------------------
# Payload construction (pure, unit-tested)
# ---------------------------------------------------------------------------


def build_sendgrid_payload(
    recipients: Sequence[str],
    subject: str,
    text_body: str,
    html_body: str | None = None,
    *,
    sender: str | None = None,
    sender_name: str | None = None,
    reply_to: str | None = None,
    headers: dict[str, str] | None = None,
    categories: Iterable[str] | None = None,
    sandbox: bool = False,
) -> dict:
    """Build a SendGrid v3 ``mail/send`` body.

    One *personalization per recipient*: addresses are not disclosed to each
    other, which matters when a rule targets several locations.
    """
    if not recipients:
        raise ValueError("at least one recipient is required")

    sender = sender or from_address()
    if not sender:
        raise ValueError("sender address is not configured (ALERT_EMAIL_FROM)")
    if not ADDRESS_RE.match(sender):
        raise ValueError(f"sender address is not a valid email: {sender!r}")

    for addr in recipients:
        if not ADDRESS_RE.match(addr):
            raise ValueError(f"recipient is not a valid email: {addr!r}")

    content = [{"type": "text/plain", "value": text_body}]
    if html_body:
        content.append({"type": "text/html", "value": html_body})

    payload: dict = {
        "personalizations": [
            {"to": [{"email": addr}], "subject": subject} for addr in recipients
        ],
        "from": {"email": sender, "name": sender_name or from_name()},
        "subject": subject,
        "content": content,
        # Reason: no open pixel / no click rewriting. Transactional mail should
        # not be tracked, and rewriting hurts deliverability.
        "tracking_settings": {
            "click_tracking": {"enable": False, "enable_text": False},
            "open_tracking": {"enable": False},
        },
    }

    reply_to = reply_to or reply_to_address()
    if reply_to:
        payload["reply_to"] = {"email": reply_to}

    if headers:
        payload["headers"] = dict(headers)

    cats = list(categories or [])
    if cats:
        payload["categories"] = cats

    if sandbox:
        # Validates the whole request without delivering anything.
        payload["mail_settings"] = {"sandbox_mode": {"enable": True}}

    return payload


def _explain_sendgrid_error(code: int, detail: str) -> str:
    hints = {
        401: "API key is missing, invalid or deleted. Re-issue a Restricted Access "
             "key with the 'Mail Send' permission.",
        403: "The From address is not a verified Sender Identity. In SendGrid go to "
             "Settings -> Sender Authentication and verify the address (Single "
             "Sender sends a confirmation email that must be clicked).",
        413: "Payload too large for the API request.",
        429: "SendGrid rate limit or plan quota reached; retry later.",
    }
    return hints.get(code, "Unexpected SendGrid response.") + (f" Provider said: {detail}" if detail else "")


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------


def _send_sendgrid(payload: dict, timeout: float) -> tuple[bool, str]:
    api_key = _env("SENDGRID_API_KEY")
    if not api_key:
        # Reason: SendGrid is owned by Twilio, which makes "we already have a
        # Twilio account" a very natural assumption. The credentials are NOT
        # interchangeable — Twilio's Account SID/Auth Token authenticate against
        # api.twilio.com, while SendGrid requires its own API key.
        hint = ""
        if _env("TWILIO_ACCOUNT_SID"):
            hint = (
                " — note that TWILIO_ACCOUNT_SID/TWILIO_AUTH_TOKEN cannot be used for "
                "email; create a SendGrid API key at app.sendgrid.com > Settings > API Keys "
                "(Mail Send permission)"
            )
        return False, "SENDGRID_API_KEY is not set" + hint

    request = urllib.request.Request(
        SENDGRID_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
    )
    request.add_header("Authorization", f"Bearer {api_key}")
    request.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            message_id = resp.headers.get("X-Message-Id", "")
            return True, f"accepted by SendGrid (HTTP {resp.status}, id={message_id or 'n/a'})"
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")[:400]
        except Exception:  # noqa: BLE001 - diagnostic only
            pass
        detail = raw
        try:
            errors = json.loads(raw).get("errors") or []
            detail = "; ".join(str(e.get("message", e)) for e in errors) or raw
        except (ValueError, AttributeError):
            pass
        return False, f"HTTP {exc.code}: {_explain_sendgrid_error(exc.code, detail)}"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"network/transport error: {exc}"


def _send_smtp(payload: dict, timeout: float) -> tuple[bool, str]:
    host = _env("ALERT_SMTP_HOST", "smtp.gmail.com")
    port = int(_env("ALERT_SMTP_PORT", "587"))
    user = _env("ALERT_SMTP_USER")
    # Reason: Google displays app passwords as 'abcd efgh ijkl mnop'; the real
    # secret excludes the spaces. Strip whitespace so a pasted credential works.
    password = "".join(os.environ.get("ALERT_SMTP_PASSWORD", "").split())
    starttls = _env("ALERT_SMTP_STARTTLS", "true").lower() in ("1", "true", "yes", "on")
    sender = payload["from"]["email"]

    if not user or not password:
        return False, "ALERT_SMTP_USER / ALERT_SMTP_PASSWORD are not set"

    msg = EmailMessage()
    msg["Subject"] = payload["subject"]
    msg["From"] = formataddr((payload["from"].get("name", ""), sender))
    msg["To"] = ", ".join(p["to"][0]["email"] for p in payload["personalizations"])
    msg["Message-ID"] = make_msgid(domain="skywindsolutions.com")
    if payload.get("reply_to"):
        msg["Reply-To"] = payload["reply_to"]["email"]
    for key, value in (payload.get("headers") or {}).items():
        msg[key] = value

    text_part = next((c["value"] for c in payload["content"] if c["type"] == "text/plain"), "")
    html_part = next((c["value"] for c in payload["content"] if c["type"] == "text/html"), None)
    msg.set_content(text_part)
    if html_part:
        msg.add_alternative(html_part, subtype="html")

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=timeout,
                                  context=ssl.create_default_context()) as smtp:
                smtp.login(user, password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as smtp:
                smtp.ehlo()
                if starttls:
                    smtp.starttls(context=ssl.create_default_context())
                    smtp.ehlo()
                smtp.login(user, password)
                smtp.send_message(msg)
        return True, f"accepted by {host}:{port}"
    except smtplib.SMTPAuthenticationError as exc:
        return False, (f"SMTP auth failed ({exc.smtp_code}). For Gmail, re-check the "
                       f"app password and that 2-Step Verification is enabled.")
    except (smtplib.SMTPException, OSError) as exc:
        return False, f"SMTP error: {exc.__class__.__name__}: {exc}"


def _send_log(payload: dict, _timeout: float) -> tuple[bool, str]:
    recipients = ", ".join(p["to"][0]["email"] for p in payload["personalizations"])
    log.info("[log transport] would send %r to %s", payload["subject"][:80], recipients)
    return True, "logged only (no delivery attempted)"


_SENDERS = {"sendgrid": _send_sendgrid, "smtp": _send_smtp, "log": _send_log}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def deliver(
    recipients: str | Sequence[str],
    subject: str,
    text_body: str,
    html_body: str | None = None,
    *,
    reply_to: str | None = None,
    headers: dict[str, str] | None = None,
    categories: Iterable[str] | None = None,
) -> tuple[bool, str]:
    """Send one logical email. Returns ``(ok, detail)``; never raises for I/O."""
    if isinstance(recipients, str):
        recipients = [recipients]

    active = transport()
    try:
        payload = build_sendgrid_payload(
            list(recipients), subject, text_body, html_body,
            reply_to=reply_to, headers=headers, categories=categories,
            sandbox=_env("SENDGRID_SANDBOX", "false").lower() in ("1", "true", "yes", "on"),
        )
    except ValueError as exc:
        return False, f"configuration error: {exc}"

    if active == "sendgrid":
        _warn_if_freemail(payload["from"]["email"])
        log.info("Sending %r to %d recipient(s) via SendGrid (key %s)",
                 subject[:80], len(recipients), mask(_env("SENDGRID_API_KEY")))

    timeout = float(_env("ALERT_SMTP_TIMEOUT_SECONDS", "20"))
    ok, detail = _SENDERS[active](payload, timeout)
    if ok:
        log.info("Email sent via %s: %s", active, detail)
    else:
        log.error("Email via %s FAILED: %s", active, detail)
    return ok, detail


def send_email(
    recipients: str | Sequence[str],
    subject: str,
    text_body: str,
    html_body: str | None = None,
    **kwargs,
) -> bool:
    """Boolean convenience wrapper, matching the existing ``send_sms`` style."""
    ok, _ = deliver(recipients, subject, text_body, html_body, **kwargs)
    return ok
