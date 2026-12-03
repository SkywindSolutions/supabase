#!/usr/bin/env python3
"""Render every river panel through Grafana itself (/api/ds/query).

Unlike validate_river_dashboard.py (which runs the SQL in psql), this posts the
panel's raw SQL to Grafana's datasource proxy, so the backend MacroExpander
($__timeFilter, $__timezone, ...) does the expansion the way the browser
request does. A panel that works in psql but fails here is a macro problem.

Template variables are pre-substituted (the browser does that, not the backend).

Usage (from supabase/docker/):
    python3 scripts/render_river_panels.py
"""
import json
import re
import subprocess
from pathlib import Path

DOCKER_DIR = Path(__file__).resolve().parents[1]
_DASH_DIR = (DOCKER_DIR / "volumes" / "grafana" / "provisioning"
             / "dashboards")
DASHES = [
    _DASH_DIR / "groups" / "grp_river" / "river_flow.json",
    _DASH_DIR / "internal" / "river_flow_verification.json",
]


def _grafana_url() -> str:
    """Grafana is not published on a host port; talk to the container IP."""
    proc = subprocess.run(
        ["docker", "inspect", "-f",
         "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
         "supabase-grafana"],
        capture_output=True, text=True)
    ip = proc.stdout.strip() or "127.0.0.1"
    return f"http://{ip}:3000"


GRAFANA = _grafana_url()
VARS = {
    "gauge:text": "SOUTH FORK PAYETTE RIVER AT LOWMAN, ID",
    "gauge": "USGS-13235000",
    "verify_lead": "1",
    "river_model": "diff_v4_gsrt",
    "location_tz": "America/Denver",
}


def _env(key: str) -> str:
    for line in (DOCKER_DIR / ".env").read_text().splitlines():
        k, _, v = line.strip().partition("=")
        if k == key:
            return v.strip().strip('"').strip("'")
    return ""


PW = _env("GRAFANA_ADMIN_PASSWORD")


def subst(sql: str) -> str:
    for name in ("gauge:text", "verify_lead", "river_model", "location_tz",
                 "gauge"):
        sql = sql.replace("${%s}" % name, VARS[name]).replace("$" + name,
                                                             VARS[name])
    return sql


def main() -> int:
    failures = 0
    for dash_path in DASHES:
        dash = json.loads(dash_path.read_text())
        internal = "internal" in str(dash_path)
        time_from, time_to = (("now-31d", "now+14d") if internal
                              else ("now-1d", "now+14d"))
        print("== %s" % dash_path.name)
        for panel in dash["panels"]:
            if panel.get("type") in ("row", "text"):
                continue
            for target in panel.get("targets", []):
                payload = {
                    "from": time_from,
                    "to": time_to,
                    "queries": [{
                        "refId": "A",
                        "datasource": {"type": "postgres",
                                       "uid": "supabase-postgres"},
                        "rawSql": subst(target["rawSql"]),
                        "format": target["format"],
                        "intervalMs": 60000,
                        "maxDataPoints": 1000,
                    }],
                }
                proc = subprocess.run(
                    ["curl", "-s", "-u", "admin:" + PW,
                     "-H", "Content-Type: application/json",
                     "-X", "POST", GRAFANA + "/api/ds/query",
                     "-d", json.dumps(payload)],
                    capture_output=True, text=True)
                try:
                    resp = json.loads(proc.stdout)
                    res = resp["results"]["A"]
                except Exception:
                    print("  panel %s %-40s BAD RESPONSE %s"
                          % (panel["id"], panel.get("title", "")[:40],
                             proc.stdout[:200]))
                    failures += 1
                    continue
                if "error" in res:
                    print("  panel %s %-40s ERROR %s"
                          % (panel["id"], panel.get("title", "")[:40],
                             res["error"]))
                    failures += 1
                    continue
                frames = res.get("frames", [])
                rows = 0
                series = 0
                for f in frames:
                    if f["schema"]["fields"]:
                        series += sum(1 for fd in f["schema"]["fields"]
                                      if fd.get("type") != "time")
                        if f["data"]["values"]:
                            rows = max(rows, len(f["data"]["values"][0]))
                    elif f["data"].get("values"):
                        rows = max(rows, len(f["data"]["values"]))
                note = ""
                if internal and panel["id"] in (31, 32):
                    note = "  (expected empty until past_record loads)"
                print("  panel %-4s %-43s series=%-3d rows=%-4d%s"
                      % (panel["id"], panel.get("title", "")[:43], series,
                         rows, note))
        print()
    print("failures:", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
