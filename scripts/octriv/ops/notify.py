"""Slack notifier for ops alerts. URL lives only in /opt/octriv-ops/slack.env (SLACK_WEBHOOK_URL=...). No-op if unset.
Same message is sent at most once per 6 hours so a failing 10-minute cron cannot spam."""
import json, hashlib, time, urllib.request
ENV = "/opt/octriv-ops/slack.env"; SEEN = "/var/lib/octriv-sweeper/notify.json"; WINDOW = 6 * 3600
def _url():
    try:
        for l in open(ENV):
            if l.startswith("SLACK_WEBHOOK_URL="): return l.split("=", 1)[1].strip().strip('"\'')
    except OSError: pass
    return ""
LEVELS = {"critical": (":red_circle:", "ACTION NEEDED"), "warning": (":large_orange_circle:", "Heads up"),
          "info": (":large_blue_circle:", "FYI"), "ok": (":large_green_circle:", "All good")}


def notify(msg, level="warning"):
    """level: critical (red: blocking, needs a person now), warning (orange: a problem the system is handling or may need you soon),
    info (blue: something happened, no action), ok (green: healthy / recovered)."""
    u = _url()
    if not u: return False
    try: seen = json.load(open(SEEN))
    except Exception: seen = {}
    k = hashlib.sha1(msg.encode()).hexdigest()[:12]; now = time.time()
    seen = {a: t for a, t in seen.items() if now - t < WINDOW}
    if k in seen: return False
    try:
        r = urllib.request.Request(u, data=json.dumps({"text": f"{LEVELS.get(level, LEVELS['warning'])[0]} *{LEVELS.get(level, LEVELS['warning'])[1]}* | {msg}"}).encode(), headers={"Content-Type": "application/json"})
        urllib.request.urlopen(r, timeout=10).read()
    except Exception: return False
    seen[k] = now
    try: json.dump(seen, open(SEEN, "w"))
    except OSError: pass
    return True
