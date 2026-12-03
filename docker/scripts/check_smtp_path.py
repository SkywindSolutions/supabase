#!/usr/bin/env python3
"""SMTP pre-flight check for the alert service.

Diagnoses *why* outbound email does or does not work from the host running the
alerts container, so a failure is never a guess. Two phases:

1. Reachability — resolve the SMTP host and try a TCP connect to each candidate
   port. This is the check that catches cloud-provider SMTP blocks (a blocked
   port fails here, long before any credential is involved).
2. Optional send — with ``--send --to you@example.com``, authenticate and
   deliver a test message, then map common provider errors to plain-English
   causes.

Configuration comes from the environment (same variables the alerts container
receives via docker-compose.alerts.yml):

    ALERT_SMTP_HOST               (default smtp.gmail.com)
    ALERT_SMTP_PORT               (default 587)
    ALERT_SMTP_USER
    ALERT_SMTP_PASSWORD
    ALERT_SMTP_STARTTLS           (default true)
    ALERT_SMTP_FROM_ADDRESS       (default: ALERT_SMTP_USER)
    ALERT_SMTP_FROM_NAME          (default Skywind Forecast Alerts)
    ALERT_SMTP_TIMEOUT_SECONDS    (default 20)

The password is never printed or logged.

Usage:
    python3 check_smtp_path.py
    python3 check_smtp_path.py --send --to ops@skywindsolutions.com
    python3 check_smtp_path.py --ports 587 465 2525

Exit codes: 0 = all checks passed, 1 = reachability or send failure.
"""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import socket
import ssl
import sys
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

DEFAULT_HOST = "smtp.gmail.com"
DEFAULT_PORTS = (587, 465, 25, 2525)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def smtp_password() -> str:
    """Read the SMTP password, tolerating Google's 4x4 grouped app-password format.

    Google displays app passwords as 'abcd efgh ijkl mnop'; pasting that verbatim
    produces a 535 authentication error that looks like a wrong password. The real
    secret excludes the spaces, so strip all whitespace.
    """
    return "".join(os.environ.get("ALERT_SMTP_PASSWORD", "").split())


def public_ip() -> str:
    """Best-effort egress IP. Used to explain allowlist-based rejections."""
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            with urllib.request.urlopen(url, timeout=8) as resp:
                return resp.read().decode().strip()
        except Exception:  # noqa: BLE001 - diagnostic only
            continue
    return "unknown"


def probe(host: str, port: int, timeout: float) -> tuple[bool, str]:
    """Attempt a bare TCP connection. Returns (ok, detail).

    IPv4 is tried first and explicitly: this host has no IPv6 default route, and
    iterating raw getaddrinfo() order reports a misleading "Network is
    unreachable" instead of the real per-port result.
    """
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        return False, f"DNS failure: {exc}"

    if not infos:
        return False, "no addresses resolved"

    infos.sort(key=lambda i: 0 if i[0] == socket.AF_INET else 1)

    errors: list[str] = []
    for family, socktype, proto, _, sockaddr in infos:
        try:
            with socket.socket(family, socktype, proto) as sock:
                sock.settimeout(timeout)
                sock.connect(sockaddr)
            return True, f"connected to {sockaddr[0]}"
        except OSError as exc:
            label = "IPv6" if family == socket.AF_INET6 else "IPv4"
            errors.append(f"{label} {sockaddr[0]}: {exc.__class__.__name__} ({exc})")

    return False, "; ".join(errors)


def explain_failure(host: str, port: int, detail: str, ip: str) -> str:
    """Attach the most likely cause to a blocked port."""
    if "enumeration" in detail.lower() or "refused" in detail.lower():
        if port in (25, 465, 587):
            return (
                f"Port {port} is refused/blocked for EVERY provider we tested, which is the "
                f"signature of a cloud-provider outbound SMTP block rather than a {host} problem.\n"
                f"      -> Open a provider support ticket to allow outbound {port} from {ip}, "
                f"or use an HTTPS-API email provider (port 443 works).\n"
                f"      -> Also rule out a LOCAL firewall: 'sudo ufw status' / "
                f"'sudo iptables -S OUTPUT'."
            )
        return f"Port {port} refused. Check the port number and any local firewall."
    if "timed out" in detail.lower():
        return (
            f"Timed out — usually a silent DROP (provider block or local firewall). "
            f"Origin IP {ip}."
        )
    return "Unreachable."


def send_test(to_addr: str, host: str, port: int, timeout: float) -> int:
    user = env("ALERT_SMTP_USER")
    password = smtp_password()
    from_addr = env("ALERT_SMTP_FROM_ADDRESS") or user
    from_name = env("ALERT_SMTP_FROM_NAME", "Skywind Forecast Alerts")
    starttls = env("ALERT_SMTP_STARTTLS", "true").lower() in ("1", "true", "yes", "on")

    missing = [k for k, v in (("ALERT_SMTP_USER", user),
                              ("ALERT_SMTP_PASSWORD", password),
                              ("ALERT_SMTP_FROM_ADDRESS", from_addr)) if not v]
    if missing:
        print(f"  SKIP: missing environment variable(s): {', '.join(missing)}")
        return 1

    msg = EmailMessage()
    msg["Subject"] = "[Skywind] SMTP path test"
    msg["From"] = formataddr((from_name, from_addr))
    msg["To"] = to_addr
    reply_to = env("ALERT_EMAIL_REPLY_TO")
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Message-ID"] = make_msgid(domain="skywindsolutions.com")
    msg.set_content(
        "This is a connectivity test from the Skywind forecast alert service.\n"
        "If you received it, outbound SMTP works from the production host.\n"
    )

    print(f"  Connecting to {host}:{port} (STARTTLS={starttls}) ...")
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
    except smtplib.SMTPAuthenticationError as exc:
        code = exc.smtp_code
        hint = {
            535: "Bad credentials. For Gmail this usually means the app password was revoked, "
                 "typed with spaces, or 2-Step Verification is off.",
            534: "Provider requires an app password / 'less secure app' alternative.",
        }.get(code, "Authentication rejected by the provider.")
        print(f"  FAIL: auth error {code}: {hint}")
        return 1
    except smtplib.SMTPSenderRefused as exc:
        print(f"  FAIL: sender refused: {exc}. The From: address is not a real mailbox "
              f"the account may send as.")
        return 1
    except (smtplib.SMTPException, OSError) as exc:
        print(f"  FAIL: {exc.__class__.__name__}: {exc}")
        return 1

    print(f"  OK: accepted by {host} for delivery to {to_addr}")
    print("  NOTE: 'accepted' is not 'delivered' — confirm it landed in the Inbox, not Spam.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="SMTP pre-flight check for the alert service.")
    parser.add_argument("--host", default=env("ALERT_SMTP_HOST", DEFAULT_HOST))
    parser.add_argument("--ports", nargs="+", type=int, default=None,
                        help=f"ports to probe (default: {env('ALERT_SMTP_PORT', '587')} plus "
                             f"{' '.join(map(str, DEFAULT_PORTS))})")
    parser.add_argument("--timeout", type=float,
                        default=float(env("ALERT_SMTP_TIMEOUT_SECONDS", "20")))
    parser.add_argument("--send", action="store_true", help="also authenticate and send a test email")
    parser.add_argument("--to", default="", help="recipient for --send")
    parser.add_argument("--json", action="store_true", help="machine-readable reachability output")
    args = parser.parse_args()

    host = args.host
    configured = int(env("ALERT_SMTP_PORT", "587"))
    ports = args.ports or sorted({configured, *DEFAULT_PORTS})

    ip = public_ip()
    print(f"SMTP pre-flight for {host}")
    print(f"  egress IP : {ip}")
    print(f"  configured: {host}:{configured}\n")

    results: dict[str, dict] = {}
    any_open = False
    for port in ports:
        ok, detail = probe(host, port, args.timeout)
        results[str(port)] = {"open": ok, "detail": detail}
        status = "OPEN  " if ok else "BLOCKED"
        print(f"  [{status}] {host}:{port}  ({detail})")
        if ok:
            any_open = True
        else:
            print(f"      {explain_failure(host, port, detail, ip)}")

    if args.json:
        print(json.dumps(results, indent=2))

    if not results[str(configured)]["open"]:
        print(f"\nRESULT: configured port {configured} is not reachable from this host.")
        print("        Credentials cannot be validated until the path is open.")
        return 1

    if not args.send:
        print(f"\nRESULT: port {configured} reachable. Re-run with "
              f"'--send --to <address>' to validate credentials.")
        return 0 if any_open else 1

    if not args.to:
        print("\nERROR: --send requires --to <address>")
        return 1

    print("\nSending test message ...")
    return send_test(args.to, host, configured, args.timeout)


if __name__ == "__main__":
    sys.exit(main())
