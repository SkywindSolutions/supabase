#!/usr/bin/env python3
"""Check whether a domain is ready for aligned email sending.

Answers one question: can we send as `anything@<domain>` and pass DMARC?

That needs **DKIM to align** with the From domain. For SendGrid that means three
CNAME records on the domain, and NO mailbox. An address such as
`alerts@skywindsolutions.com` does not have to exist — SendGrid signs the
message with the domain key and the Return-Path/bounce domain is SendGrid's, so
nothing has to be received at our domain. Replies are directed by the Reply-To
header instead.

Checks performed:

* ``s1._domainkey.<domain>`` and ``s2._domainkey.<domain>`` → CNAME to SendGrid
* apex TXT SPF record present (informational: DKIM alignment alone satisfies DMARC)
* ``_dmarc.<domain>`` TXT policy (informational: p=none still passes, just weaker)

Usage:
    python3 check_email_dns.py skywindsolutions.com
    python3 check_email_dns.py skywind-alerts.com

Exit codes: 0 = DKIM aligned (safe to switch the From address), 1 = not ready.
Uses DNS-over-HTTPS on 443 so it works from hosts with odd egress rules, and
falls back to local ``dig``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request

DOH = "https://dns.google/resolve"
DOH_HEADERS = {"Accept": "application/dns-json"}
TYPE_CNAME = 5
TYPE_TXT = 16


def resolve(name: str, rtype: str) -> list[str]:
    """Return answer strings for name/type, via DoH then dig."""
    records: list[str] = []
    query = urllib.parse.urlencode({"name": name, "type": rtype})
    try:
        req = urllib.request.Request(f"{DOH}?{query}", headers=DOH_HEADERS)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        for ans in data.get("Answer") or []:
            rtype_num = ans.get("type")
            if rtype == "CNAME" and rtype_num == TYPE_CNAME:
                records.append(ans.get("data", "").rstrip("."))
            elif rtype == "TXT" and rtype_num == TYPE_TXT:
                records.append(ans.get("data", "").replace('"', ""))
        if records:
            return records
    except Exception:  # noqa: BLE001 - fall through to dig
        pass

    if shutil.which("dig"):
        try:
            out = subprocess.run(
                ["dig", "+short", rtype, name], capture_output=True, text=True, timeout=15
            ).stdout
            for line in out.splitlines():
                line = line.strip().rstrip(".")
                if line:
                    records.append(line.replace('"', "") if rtype == "TXT" else line)
        except Exception:  # noqa: BLE001
            pass
    return records


def main() -> int:
    domain = (sys.argv[1] if len(sys.argv) > 1 else "skywindsolutions.com").strip().lower()
    print(f"Email authentication readiness for: {domain}\n")

    ok = True
    print("DKIM (the check that matters — must align with the From domain)")
    for selector in ("s1", "s2"):
        host = f"{selector}._domainkey.{domain}"
        targets = resolve(host, "CNAME")
        if not targets:
            print(f"  [MISSING] {host} — no CNAME record")
            ok = False
        else:
            to_sendgrid = any("sendgrid" in t.lower() for t in targets)
            mark = "OK     " if to_sendgrid else "SUSPECT"
            print(f"  [{mark}] {host} -> {targets[0]}")
            if not to_sendgrid:
                print("            not pointing at SendGrid; DKIM will not align")
                ok = False

    print("\nSPF (envelope sender is SendGrid's bounce domain, so this is informational)")
    spf = [r for r in resolve(domain, "TXT") if r.lower().startswith("v=spf1")]
    if spf:
        includes = spf[0].lower().count("include:")
        print(f"  [INFO   ] {spf[0][:110]}")
        print(f"            {includes} include: entries — DNS lookup budget is 10")
    else:
        print("  [WARN   ] no SPF TXT record at the apex")

    print("\nDMARC (informational)")
    dmarc = [r for r in resolve(f"_dmarc.{domain}", "TXT") if r.lower().startswith("v=dmarc1")]
    if dmarc:
        print(f"  [INFO   ] {dmarc[0][:110]}")
    else:
        print("  [WARN   ] no DMARC record — mail still delivers, but you get no reporting")

    print()
    if ok:
        print("RESULT: READY — you can send as <anything>@" + domain)
        print(f"        Set ALERT_EMAIL_FROM=alerts@{domain} (no mailbox required).")
        return 0
    print("RESULT: NOT READY — DKIM is not aligned for this domain.")
    print("        In SendGrid: Settings > Sender Authentication > Domain Authentication,")
    print(f"        authenticate {domain}, then add the CNAMEs it shows at your DNS host.")
    print("        Re-run this script until both s1/s2 report OK.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
