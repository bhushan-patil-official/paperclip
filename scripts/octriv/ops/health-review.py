#!/usr/bin/env python3
"""Permanent Paperclip health review (replaces the session-only cron). No LLM. Every 30 min from cron.
Problems -> alerts log + Slack (deduped 6h by notify.py). Writes /var/lib/octriv-sweeper/health.json; one 'all clear' Slack post per day at 08:xx UTC."""
import json, subprocess, sys, time, os, shutil
from datetime import datetime, timezone
sys.path.insert(0, "/opt/octriv-ops"); import notify
ALERTS = "/var/log/octriv-sweeper-alerts.log"; OUT = "/var/lib/octriv-sweeper/health.json"
def sh(a, inp=None, t=60): return subprocess.run(a, input=inp, capture_output=True, text=True, timeout=t)
def sql(q): return [l.split("|") for l in sh(["docker","exec","paperclip-db","psql","-U","paperclip","-d","paperclip","-At","-F|","-c",q]).stdout.strip().splitlines() if l]

import re as _re
def label(ident, title):
    m = _re.search(r"\[((?:CQP|TRAK|WOR)-\d+)\]", title or "")
    jira = m.group(1) if m else None
    head = f"{jira} ({ident})" if jira else ident
    links = f"https://paperclip.octriv.com/OCTPC/issues/{ident}" + (f" | https://octriv.atlassian.net/browse/{jira}" if jira else "")
    return f"{head} \"{(title or '')[:70]}\" {links}"

problems = []
def _level(m):
    if m.startswith("WAITING ON YOU") or m.startswith("sweeper has not run") or "is not running" in m or "board API" in m or "almost full" in m:
        return "critical"
    return "warning"


def bad(m):
    problems.append(m)
    with open(ALERTS, "a") as f: f.write(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} HEALTH {m}\n")
    notify.notify(m, _level(m))
# 1 sweeper alive
try:
    age = (time.time() - os.path.getmtime("/var/log/octriv-sweeper.log")) / 60
    if age > 25: bad(f"sweeper has not run for {age:.0f} min")
except OSError: bad("sweeper log missing")
# 2 containers
up = sh(["docker","ps","--format","{{.Names}}"]).stdout.split()
for c in ("paperclip-server", "paperclip-db"):
    if c not in up: bad(f"container {c} is not running")
# 3 board API auth
try:
    r = sh(["docker","exec","-i","paperclip-server","node","/opt/octriv/sweeper-act.mjs"], json.dumps([{"op":"get","path":"/companies"}]))
    h = json.loads(r.stdout.strip().splitlines()[-1])[0].get("http")
    if h != 200: bad(f"Paperclip board API returned {h} (token rejected or API down); sweeper cannot act")
except Exception as e: bad(f"Paperclip board API check failed: {str(e)[:80]}")
# 4 disk
free = shutil.disk_usage("/").free / 2**30
if free < 4: bad(f"disk is almost full: {free:.1f} GB free")
elif free < 8: bad(f"disk is low: {free:.1f} GB free (Paperclip redeploy needs 25 GB)")
# 5 failing runs
try:
    f = sql("select count(*) from heartbeat_runs where created_at>now()-interval '1 hour' and status in ('failed','timed_out')")[0][0]
    if int(f) >= 5: bad(f"{f} agent runs failed or timed out in the last hour")
except Exception: pass
# 6 agent tickets that are blocked with NO open blocker (covers: blockers all done, no blocker relation at all, Paperclip repair-exhausted parking)
try:
    for ident, title, why, mins in sql("""select i.identifier, replace(i.title,'|','/'),
        case when (select c.body from issue_comments c where c.issue_id=i.id order by c.created_at desc limit 1) ~ 'unchanged_source_state_exhausted|disposition repair' then 'Paperclip gave up on it (repair exhausted)' else 'nothing is blocking it' end,
        round(extract(epoch from now()-i.updated_at)/60)
        from issues i where i.status='blocked' and i.assignee_agent_id is not null and i.hidden_at is null and i.updated_at<now()-interval '60 minutes'
        and not exists(select 1 from issue_relations r join issues b on b.id=r.issue_id where r.type='blocks' and r.related_issue_id=i.id and b.status not in ('done','cancelled'))"""):
        bad(f"{label(ident, title)} has been blocked for {int(float(mins))//60}h{int(float(mins))%60:02d}m and {why}")
except Exception: pass
# 6b any agent ticket blocked for 8+ hours, even with open blockers (a long chain is worth a look)
try:
    for ident, title, hrs in sql("""select i.identifier, replace(i.title,'|','/'), round(extract(epoch from now()-i.updated_at)/3600) from issues i
        where i.status='blocked' and i.assignee_agent_id is not null and i.hidden_at is null and i.updated_at<now()-interval '8 hours'
        and i.origin_kind is distinct from 'routine_execution'"""):
        bad(f"{label(ident, title)} has been blocked for {hrs}h")
except Exception: pass
# 7 agent-owned tickets idle with no run
try:
    n = sql("""select count(*) from issues i where i.assignee_agent_id is not null and i.status in ('todo','in_progress') and i.hidden_at is null
      and i.origin_kind is distinct from 'routine_execution' and i.updated_at<now()-interval '4 hours'
      and not exists(select 1 from heartbeat_runs r where r.context_snapshot->>'issueId'=i.id::text and r.created_at>now()-interval '4 hours')""")[0][0]
    if int(n) >= 2: bad(f"{n} agent tickets have had no activity or run for 4+ hours")
except Exception: pass
# 11 things waiting on Bhushan: confirmation cards and ACTION NEEDED tickets, unanswered for 30+ minutes (reminded every 6h)
try:
    for ident, title, prompt, mins in sql("""select i.identifier, replace(i.title,'|','/'), replace(left(coalesce(t.payload->>'prompt',t.title,''),140),'|','/'),
        round(extract(epoch from now()-t.created_at)/60) from issue_thread_interactions t join issues i on i.id=t.issue_id
        where t.status='pending' and t.created_at<now()-interval '30 minutes' and i.status not in ('done','cancelled')"""):
        bad(f"WAITING ON YOU ({int(float(mins))} min): {label(ident, title)} asks: {prompt}")
except Exception: pass
try:
    for ident, title, mins in sql("""select i.identifier, replace(i.title,'|','/'), round(extract(epoch from now()-i.created_at)/60) from issues i
        where i.assignee_user_id is not null and i.title ilike 'ACTION NEEDED%' and i.status in ('todo','in_progress','blocked') and i.hidden_at is null
        and i.created_at<now()-interval '30 minutes'"""):
        bad(f"WAITING ON YOU ({int(float(mins))//60}h): {label(ident, title)}")
except Exception: pass
now = datetime.now(timezone.utc)
json.dump({"at": now.isoformat(), "problems": problems}, open(OUT, "w"))
if not problems and now.hour == 8 and now.minute < 30:
    notify.notify(f"{now.strftime('%Y-%m-%d %H:%M')} UTC. Sweeper, Paperclip API, containers and disk are fine.", "ok")
