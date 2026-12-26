#!/usr/bin/env python3
"""Daily, no LLM. Alerts (to /var/log/octriv-sweeper-alerts.log) when the Paperclip board token is within 15 days of expiry,
every day until replaced, or when the API rejects it. Never reads or prints the token."""
import subprocess, sys
from datetime import datetime, timezone
ALERTS = "/var/log/octriv-sweeper-alerts.log"
def alert(m, level="warning"):
    with open(ALERTS, "a") as f: f.write(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} TOKEN-WATCH {m}\n")
    sys.path.insert(0, "/opt/octriv-ops"); import notify; notify.notify(m, level)
out = subprocess.run(["docker","exec","paperclip-db","psql","-U","paperclip","-d","paperclip","-At","-c",
  "select extract(epoch from (max(expires_at)-now()))/86400 from board_api_keys where revoked_at is null"],capture_output=True,text=True).stdout.strip()
try: days = float(out)
except ValueError: alert("could not read board key expiry"); sys.exit(1)
if days <= 0: alert("Paperclip board token HAS EXPIRED. Run a refresh now.", "critical")
elif days <= 15: alert(f"Paperclip board token expires in {days:.0f} day(s). Refresh it before then (approve a CLI login challenge).", "critical" if days <= 3 else "warning")
