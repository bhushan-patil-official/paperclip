#!/usr/bin/env python3
"""Octriv stall sweeper: finds Paperclip tickets that are stuck and un-sticks them. No LLM, no cost.

  sweeper.py                      dry run (prints what it WOULD do)
  sweeper.py --apply              act (comments / status changes via the board API inside the container)
  sweeper.py --apply --close-merged   also close in_review tickets whose PR is merged on GitHub

What it fixes (all of these were done by hand before):
  1. STALE HAND-OFF: ticket assigned to an agent, last note not from that agent, no run since, nothing queued,
     idle > STALE_MIN, no open blockers, agent not busy  ->  comment that wakes the agent.
  2. SYSTEM-BLOCKED: ticket blocked by Paperclip itself ("No live execution path") with no open blockers  ->  todo + comment.
  3. MERGED PR: in_review ticket whose newest PR is merged on GitHub  ->  done + comment, then refresh Jira via the PM sync routine.
Safety: max actions per run, per-ticket cooldown and daily cap (then it escalates with an ACTION NEEDED comment and stops),
never touches tickets assigned to a person, done/cancelled tickets, paused agents, the paused Calduro project, or routine tasks.
"""
import json, os, re, subprocess, sys, time, urllib.parse, urllib.request, urllib.error
from datetime import datetime, timezone

APPLY = "--apply" in sys.argv
CLEAN = "--no-clean" not in sys.argv
CLOSE_MERGED = "--close-merged" in sys.argv
COMPANY = "22f47496-cd16-4273-a4de-e1c3ad306ad9"
CALDURO = "11225221-ae0e-432b-b0f8-a856b1801bd4"
SYNC_ROUTINE = {  # project id -> daily Jira status-sync routine (used to refresh Jira after closing merged tickets)
    "616df63e-ee5d-48c6-9fd2-47268f6ee77b": "b66d3c4a-e085-497f-a2f7-501003eb0121",  # Cartquad
    "586e645a-1825-47b3-8cf2-835c902b8dff": "61809c58-d13f-458a-bb12-84e9fea5f399",  # Workqube
    "bfbaf781-eaae-43d1-961b-0f8edfad88ee": "8bc82dbc-8b46-491e-a503-76f3d4fe3dc5",  # Trakby
}
STALE_MIN = 5
CLEAN_AFTER_H = 2      # finished tickets must be idle this long before their worktree is cleaned
CLEAN_BATCH = 25       # workspaces checked per run
CLEAN_RETRY_H = 6      # re-check a blocked/warned workspace only this often
BUSY_GRACE_MIN = 30   # a busy agent hides a stale ticket for at most this long
MAX_ACTIONS = 4
COOLDOWN_MIN = 45
MAX_PER_DAY = 3
BLOCKED_COOLDOWN_H = 6
STATE = "/var/lib/octriv-sweeper/state.json"
LOG = "/var/log/octriv-sweeper.log"
ALERTS = "/var/log/octriv-sweeper-alerts.log"
now = time.time()


def log(msg):
    line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}Z {'APPLY' if APPLY else 'DRY'} {msg}"
    print(line)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
        lines = open(LOG).read().splitlines()
        if len(lines) > 4000:
            open(LOG, "w").write("\n".join(lines[-2000:]) + "\n")
    except Exception:
        pass


def psql(sql):
    p = subprocess.run(["docker", "exec", "-i", "paperclip-db", "psql", "-U", "paperclip", "-d", "paperclip", "-At", "-v", "ON_ERROR_STOP=1"],
                       input=f"select coalesce(json_agg(t),'[]'::json) from ({sql}) t;", capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(p.stderr[:400])
    return json.loads(p.stdout.strip() or "[]")


def act(actions):
    if not actions:
        return []
    path = "/opt/octriv/sweeper-act.mjs" if subprocess.run(["docker", "exec", "paperclip-server", "test", "-f", "/opt/octriv/sweeper-act.mjs"]).returncode == 0 else "/paperclip/tools/sweeper-act.mjs"
    p = subprocess.run(["docker", "exec", "-i", "paperclip-server", "node", path],
                       input=json.dumps(actions), capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(p.stderr[:400])
    return json.loads(p.stdout.strip().splitlines()[-1])


def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {}


def save_state(s):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(s, open(STATE, "w"))


def github_token():
    p = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n", capture_output=True, text=True, timeout=20)
    m = re.search(r"^password=(.*)$", p.stdout, re.M)
    return m.group(1) if m else None


def gh_pr(token, repo, number):
    req = urllib.request.Request(f"https://api.github.com/repos/bhushan-patil-official/{repo}/pulls/{number}",
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError:
        return None


CANDIDATES = f"""
with last_c as (
  select distinct on (c.issue_id) c.issue_id, c.created_at as at, c.author_agent_id as by_agent, c.body
  from issue_comments c order by c.issue_id, c.created_at desc)
select i.id, i.identifier, i.status, i.project_id, i.assignee_agent_id as agent_id, a.name as agent, left(i.title,60) as title,
  extract(epoch from (now() - greatest(coalesce(lc.at, i.updated_at), i.updated_at)))/60 as idle_min,
  lc.by_agent as last_by_agent, left(coalesce(lc.body,''),240) as last_body,
  exists(select 1 from heartbeat_runs r where r.agent_id=i.assignee_agent_id and r.context_snapshot->>'issueId'=i.id::text and r.status in ('queued','running','scheduled_retry')) as live_run,
  exists(select 1 from agent_wakeup_requests w where w.agent_id=i.assignee_agent_id and w.payload->>'issueId'=i.id::text and (w.status in ('queued','claimed') or (w.status='deferred_issue_execution' and exists(select 1 from heartbeat_runs hr where hr.id=i.execution_run_id and hr.status in ('queued','running'))))) as live_wake,
  exists(select 1 from heartbeat_runs r where r.agent_id=i.assignee_agent_id and r.context_snapshot->>'issueId'=i.id::text and r.created_at > coalesce(lc.at, i.updated_at) and not (r.status='cancelled' and r.started_at is null)) as ran_since,
  exists(select 1 from heartbeat_runs r where r.agent_id=i.assignee_agent_id and r.status in ('running','queued')) as agent_busy,
  exists(select 1 from issue_relations rel join issues b on b.id=rel.issue_id where rel.type='blocks' and rel.related_issue_id=i.id and b.status not in ('done','cancelled')) as open_blockers
from issues i join agents a on a.id=i.assignee_agent_id left join last_c lc on lc.issue_id=i.id
where i.company_id='{COMPANY}' and i.assignee_agent_id is not null and i.assignee_user_id is null and i.hidden_at is null
  and i.status in ('todo','in_progress','in_review','blocked')
  and a.status not in ('paused','terminated') and a.name not like '%retired%'
  and coalesce(i.project_id::text,'') <> '{CALDURO}'
  and i.origin_kind is distinct from 'routine_execution' and i.origin_kind not like 'task_watchdog%'
"""


def cleanup_worktrees(state):
    """Archive (= Paperclip removes the git worktree) isolated workspaces of finished tickets, but ONLY when
    Paperclip's own close-readiness check says `ready` (clean, nothing unpushed, ticket not open)."""
    skip = state.setdefault("_wsskip", {})
    for k in [k for k, t in skip.items() if now - t > CLEAN_RETRY_H * 3600]:
        skip.pop(k)
    cand = psql(f"""select w.id, i.identifier, i.status as tstatus from execution_workspaces w join issues i on i.id=w.source_issue_id
      where w.company_id='{COMPANY}' and w.status='active' and w.mode='isolated_workspace' and w.cwd is not null
        and i.status in ('done','cancelled') and i.updated_at < now() - interval '{CLEAN_AFTER_H} hours'
      order by i.updated_at limit 200""")
    cand = [c for c in cand if c["id"] not in skip][:CLEAN_BATCH]
    if not cand:
        return
    res = act([{"op": "ws_readiness", "workspaceId": c["id"]} for c in cand])
    ready = []
    for c, r in zip(cand, res):
        harmless = (r.get("state") == "ready_with_warnings" and r.get("warnings")
                    and all(re.search(r"\d+ commits? behind origin/", w) for w in r["warnings"])
                    and (r.get("git") or {}).get("ahead") == 0 and (r.get("git") or {}).get("dirty") == 0)
        if r.get("state") == "ready" or harmless:
            ready.append(c)
        else:
            skip[c["id"]] = now
            log(f"{'CLEANSKIP':9} {c['identifier']} ({c['tstatus']}): {r.get('state')} {(r.get('blocking') or [''])[0][:70]}")
    for c in ready:
        log(f"{'CLEAN':9} {c['identifier']} ({c['tstatus']}): ready -> archive worktree")
    if ready and APPLY:
        out = act([{"op": "ws_archive", "workspaceId": c["id"], "reason": "auto-cleanup: ticket finished, close-readiness ready (sweeper)"} for c in ready])
        bad = [x for x in out if x.get("error") or (x.get("http") and x["http"] >= 300)]
        log(f"{'CLEANDONE':9} archived {len(out) - len(bad)} workspace(s), {len(bad)} failed" + (f": {bad}" if bad else ""))


ORPHAN_ROOTS = {
    "cartquad-pulse": "/paperclip/instances/default/projects/22f47496-cd16-4273-a4de-e1c3ad306ad9/616df63e-ee5d-48c6-9fd2-47268f6ee77b/cartquad-pulse",
    "workspace-booking": "/paperclip/instances/default/projects/22f47496-cd16-4273-a4de-e1c3ad306ad9/586e645a-1825-47b3-8cf2-835c902b8dff/workspace-booking",
    "trakby": "/paperclip/instances/default/projects/22f47496-cd16-4273-a4de-e1c3ad306ad9/bfbaf781-eaae-43d1-961b-0f8edfad88ee/trakby",
}


def cleanup_orphan_worktrees():
    """Worktrees that agents made by hand (Paperclip does not track them, so nothing else ever cleans them).
    Remove one ONLY when: not tracked by Paperclip, working tree clean, nothing unpushed, and its branch has a MERGED PR.
    A fresh worktree at main has no merged PR, so work in progress can never match."""
    import urllib.parse
    tracked = {r["cwd"] for r in psql(f"select cwd from execution_workspaces where company_id='{COMPANY}' and status='active' and cwd is not null")}
    token = github_token()
    if not token:
        return
    removed = 0
    for repo, root in ORPHAN_ROOTS.items():
        p = subprocess.run(["docker", "exec", "-u", "node", "paperclip-server", "git", "-C", root, "worktree", "list", "--porcelain"], capture_output=True, text=True, timeout=60)
        for blk in p.stdout.split("\n\n"):
            path = next((l[9:] for l in blk.splitlines() if l.startswith("worktree ")), None)
            if not path or "/.paperclip/worktrees/" not in path or path in tracked or path == root:
                continue
            q = subprocess.run(["docker", "exec", "-u", "node", "paperclip-server", "sh", "-c",
                                f"cd '{path}' && echo $(git rev-parse --abbrev-ref HEAD) $(git status --porcelain | wc -l) $(git log --oneline --not --remotes | wc -l)"], capture_output=True, text=True, timeout=60)
            parts = q.stdout.split()
            if len(parts) != 3 or parts[1] != "0" or parts[2] != "0":
                continue
            branch = parts[0]
            prs = gh_get(token, f"/repos/bhushan-patil-official/{repo}/pulls?state=all&head=bhushan-patil-official:{urllib.parse.quote(branch, safe='')}") or []
            if not any(x.get("merged_at") for x in prs):
                continue
            log(f"{'ORPHAN':9} {repo}: {path.split('/worktrees/')[-1]} (branch {branch}) clean, pushed, PR merged -> remove worktree")
            if APPLY and removed < 5:
                r = subprocess.run(["docker", "exec", "-u", "node", "paperclip-server", "git", "-C", root, "worktree", "remove", path], capture_output=True, text=True, timeout=120)
                if r.returncode != 0:
                    log(f"{'WARN':9} could not remove {path}: {r.stderr[:120]}")
                else:
                    removed += 1


def human_handoffs(state):
    """Tickets an agent assigned to Bhushan (a step only a person can do). Two guarantees, so Bhushan never has to touch Paperclip:
    1) every such ticket carries an ACTION NEEDED comment; 2) it closes itself once the PR it refers to is merged/closed or its
    head commit changes (Bhushan pushed his part), which also unblocks whatever waits on it."""
    rows = psql(f"""select i.id, i.identifier, i.title, i.description, i.project_id, extract(epoch from i.created_at) as created_epoch,
        exists(select 1 from issue_comments c where c.issue_id=i.id and c.body ilike '%ACTION NEEDED%') as has_note
        from issues i where i.company_id='{COMPANY}' and i.assignee_user_id is not null and i.status in ('todo','in_progress','blocked')
        and i.created_by_agent_id is not null and i.created_at < now() - interval '5 minutes' and i.description ~ 'github.com/[^/ ]+/[^/ ]+/pull/[0-9]+' limit 20""")
    hh = state.setdefault("_hh", {})
    token = github_token()
    todo = []
    for r in rows:
        m = re.search(r"github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)", r["description"] or "")
        if not m or not token:
            continue
        pr = gh_pr(token, m.group(2), m.group(3))
        if not pr:
            continue
        sha = pr["head"]["sha"]; rec = hh.setdefault(r["identifier"], {"sha": sha, "noted": False})
        if r["has_note"] and not rec["noted"] and r.get("project_id") in SYNC_ROUTINE:
            todo.append({"op": "run_routine", "routineId": SYNC_ROUTINE[r["project_id"]]}); rec["noted"] = True
            log(f"{'HANDOFF':9} {r['identifier']}: trigger Jira sync to mirror ACTION NEEDED")
        if not r["has_note"] and not rec["noted"]:
            body = (f"ACTION NEEDED (Bhushan): {r['title']}. This is a step only a person can do (an agent lacks the permission). "
                    f"Details are in the ticket description. You do not need to update this ticket: it closes itself when PR #{m.group(3)} changes or merges. "
                    "[Auto-added by the sweeper because the creating agent left no instructions.]")
            todo.append({"op": "comment", "issueId": r["id"], "body": body}); rec["noted"] = True
            if r.get("project_id") in SYNC_ROUTINE:
                todo.append({"op": "run_routine", "routineId": SYNC_ROUTINE[r["project_id"]]})
            log(f"{'HANDOFF':9} {r['identifier']}: added ACTION NEEDED note")
        newer = False
        try:
            req = urllib.request.Request(f"https://api.github.com/repos/{m.group(1)}/{m.group(2)}/commits/{sha}", headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=20) as rr:
                cd = json.loads(rr.read())["commit"]["committer"]["date"]
            newer = datetime.strptime(cd, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() > float(r["created_epoch"]) + 120
        except Exception:
            pass
        if "workflows" in ((r["description"] or "") + (r["title"] or "")).lower():
            # a person has to push a .github/workflows file: only that (or a merge/close) completes the ticket
            files = gh_get(token, f"/repos/{m.group(1)}/{m.group(2)}/pulls/{m.group(3)}/files?per_page=100") or []
            newer = any(str(f.get("filename", "")).startswith(".github/workflows/") for f in files)
            sha = rec["sha"]
        if pr.get("merged") or pr["state"] != "open" or sha != rec["sha"] or newer:
            why = "merged" if pr.get("merged") else ("closed" if pr["state"] != "open" else "updated with new commits")
            todo.append({"op": "comment", "issueId": r["id"], "body": f"[Auto-close] PR #{m.group(3)} was {why}: the manual step is done. Closing this ticket so the work waiting on it continues."})
            todo.append({"op": "status", "issueId": r["id"], "status": "done"})
            log(f"{'HANDOFF':9} {r['identifier']}: PR #{m.group(3)} {why} -> close")
            hh.pop(r["identifier"], None)
    if APPLY:
        json.dump(state, open(STATE, "w"))
    if todo and APPLY:
        res = act(todo)
        log(f"{'APPLY':9} HANDOFF {len(todo)} action(s), {sum(1 for x in res if x.get('http', 500) >= 300)} failed")


def gh_get(token, path):
    req = urllib.request.Request("https://api.github.com" + path, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except Exception:
        return None


REPOS = ["cartquad-pulse", "workspace-booking", "trakby"]


JIRA_ENV = "/opt/octriv-ops/jira.env"
JIRA_KEY_RE = re.compile(r"\[(?:Jira )?((?:TRAK|CQP|WOR)-\d+)\]")
ATT_MAX_BYTES = 10 * 1024 * 1024
ATT_OK_TYPES = ("image/", "application/pdf", "application/json", "text/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _jira_env():
    try:
        return dict(l.strip().split("=", 1) for l in open(JIRA_ENV) if "=" in l and not l.startswith("#"))
    except Exception:
        return None


def _jira_open(env, path):
    import base64
    auth = base64.b64encode(f"{env['JIRA_EMAIL']}:{env['JIRA_TOKEN']}".encode()).decode()
    return urllib.request.Request(f"https://{env['JIRA_SITE']}{path}", headers={"Authorization": "Basic " + auth, "Accept": "application/json"})


def sync_jira_attachments(state):
    """Zero-token: copy new Jira attachments (designs, .md, .json ...) onto the matching open Paperclip ticket.
    Runs on the host with the Jira API token (agents never see it); uploads with the board credential inside the container."""
    env = _jira_env()
    if not env:
        return
    done = state.setdefault("_jira_att", {})
    rows = psql("select i.id, i.identifier, i.title, i.company_id from issues i where i.status not in ('done','cancelled') and i.origin_kind='manual' and i.created_at > now() - interval '30 days' and i.title ~ '\\[(Jira )?(TRAK|CQP|WOR)-[0-9]+\\]'")
    for r in rows:
        m = JIRA_KEY_RE.search(r["title"])
        if not m:
            continue
        key = m.group(1)
        try:
            with urllib.request.urlopen(_jira_open(env, f"/rest/api/3/issue/{key}?fields=attachment"), timeout=30) as resp:
                atts = json.load(resp)["fields"].get("attachment", [])
        except Exception as e:
            log(f"WARN      jira attachments {key}: {e}")
            continue
        have = {a["original_filename"] for a in psql(f"select a.original_filename from issue_attachments ia join assets a on a.id=ia.asset_id where ia.issue_id='{r['id']}'")}
        new = [a for a in atts if str(a["id"]) not in done.get(key, []) and a["filename"] not in have]
        pushed, skipped = [], []
        for a in new:
            mime = a.get("mimeType", "")
            if a.get("size", 0) > ATT_MAX_BYTES or not (mime.startswith(ATT_OK_TYPES) or a["filename"].lower().endswith((".md", ".json", ".txt"))):
                skipped.append(a["filename"]); done.setdefault(key, []).append(str(a["id"])); continue
            try:
                op = urllib.request.build_opener(_NoRedirect)
                try:
                    op.open(_jira_open(env, f"/rest/api/3/attachment/content/{a['id']}"), timeout=60)
                    raise RuntimeError("no redirect from Jira")
                except urllib.error.HTTPError as he:
                    loc = he.headers.get("Location")
                    if he.code not in (301, 302, 303, 307) or not loc:
                        raise
                data = urllib.request.urlopen(urllib.request.Request(loc), timeout=60).read()
                safe = re.sub(r"[^\w.\- ]+", "_", a["filename"])
                tmp = f"/tmp/jiraatt-{a['id']}-{safe.replace(' ', '_')}"
                open(tmp, "wb").write(data)
                subprocess.run(["docker", "cp", tmp, f"paperclip-server:{tmp}"], check=True, capture_output=True)
                os.remove(tmp)
                res = act([{"op": "attach_file", "companyId": r["company_id"], "issueId": r["id"], "path": tmp, "filename": a["filename"], "contentType": mime or "application/octet-stream"}])
                subprocess.run(["docker", "exec", "paperclip-server", "rm", "-f", tmp], capture_output=True)
                if res and res[0].get("http", 0) < 300:
                    pushed.append(a["filename"]); done.setdefault(key, []).append(str(a["id"]))
                else:
                    log(f"WARN      jira attachment upload {key} {a['filename']}: {res}")
            except Exception as e:
                log(f"WARN      jira attachment {key} {a['filename']}: {e}")
        if pushed or skipped:
            log(f"{'JIRAATT':9} {key} -> {r['identifier']}: copied {pushed or '-'}; skipped {skipped or '-'}")
        if pushed:
            act([{"op": "comment", "issueId": r["id"], "body": f"[Auto] Copied from Jira {key} to this ticket: {', '.join(pushed)}. Read them with `python3 /opt/octriv/attach.py pull` (open every image/.md/.json) before you spec, build or review."}])


LLM_SYNC = False   # True = old behaviour (a PM LLM run on every status change / hourly). The script below does the mirroring for free.
JIRA_STATUS_TRANSITIONS_NOTE = "Rules follow WORKFLOW.md 2b; In Review / Triage / Backlog are Bhushan's and are never touched."


def _jira(env, method, path, body=None):
    import base64
    auth = base64.b64encode(f"{env['JIRA_EMAIL']}:{env['JIRA_TOKEN']}".encode()).decode()
    req = urllib.request.Request(f"https://{env['JIRA_SITE']}{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Basic " + auth, "Accept": "application/json", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


_MEMO = {}


def _pr_merged(token, key):
    if ("m", key) in _MEMO:
        return _MEMO[("m", key)]
    _MEMO[("m", key)] = _pr_merged_raw(token, key)
    return _MEMO[("m", key)]


def _pr_for(token, key):
    if ("f", key) not in _MEMO:
        _MEMO[("f", key)] = _pr_for_raw(token, key)
    return _MEMO[("f", key)]


def _repo_prs(token, repo):
    """Last 100 PRs of a repo (any state), listed once per run. The search API is limited to 30 requests a minute and starved this."""
    if ("l", repo) not in _MEMO:
        _MEMO[("l", repo)] = gh_get(token, f"/repos/bhushan-patil-official/{repo}/pulls?state=all&per_page=100&sort=updated&direction=desc") or []
    return _MEMO[("l", repo)]


def _pr_merged_raw(token, key):
    p = _pr_for_raw(token, key)
    return bool(p and p["merged"])


def _pr_for_raw(token, key):
    """The newest PR whose title carries [KEY]: number, url, title, created, open, merged. None if there is none."""
    repo = {"TRAK": "trakby", "CQP": "cartquad-pulse", "WOR": "workspace-booking"}[key.split("-")[0]]
    hits = [x for x in _repo_prs(token, repo) if f"[{key}]" in (x.get("title") or "")]
    if not hits:
        return None
    it = max(hits, key=lambda x: x["number"])
    return {"repo": repo, "number": it["number"], "url": it["html_url"], "title": it["title"], "created": it.get("created_at", ""),
            "open": it.get("state") == "open", "merged": bool(it.get("merged_at"))}


def sync_jira_subtasks(env, token, state, key, subs, pr, own=frozenset()):
    """Sub-tasks are the story's checklist (WORKFLOW 2m): link each to the PR, In Progress at its first commit, Done at merge. Zero tokens."""
    if not pr or not subs:
        return
    commits = gh_get(token, f"/repos/bhushan-patil-official/{pr['repo']}/pulls/{pr['number']}/commits?per_page=100") or []
    linked = state.setdefault("_jira_prlink", {})
    keyed_any = any(c["commit"]["message"].lstrip().upper().startswith(x["key"].upper()) for c in commits for x in subs)
    for sub in subs:
        sk, st = sub["key"], sub["fields"]["status"]["name"]
        if sk in own:      # worked as its own Paperclip ticket: never mirrored from the story's PR
            continue
        mine = [c for c in commits if c["commit"]["message"].lstrip().upper().startswith(sk.upper())]
        # Fallback when the builder did not key its commits to sub-tasks: the story's PR covers every non-manual sub-task
        # that already existed when the PR was opened (a sub-task added later is not in that PR).
        if not mine and not keyed_any and commits and not sub["fields"]["summary"].lstrip().upper().startswith("MANUAL"):
            try:
                sub_created = _jira(env, "GET", f"/rest/api/2/issue/{sk}?fields=created")["fields"]["created"].replace("+0000", "+00:00")
                if pr.get("created") and datetime.fromisoformat(sub_created) <= datetime.fromisoformat(pr["created"].replace("Z", "+00:00")):
                    mine = commits[:1]
            except Exception:
                pass
        # link the PR on the sub-task once (Jira dev panel does this for commits; this also covers the PR itself)
        if mine and linked.get(sk) != pr["number"]:
            log(f"{'JIRASUB':9} {sk}: link PR #{pr['number']}")
            if APPLY:
                try:
                    _jira(env, "POST", f"/rest/api/2/issue/{sk}/remotelink", {"object": {"url": pr["url"], "title": f"PR #{pr['number']}: {pr['title'][:80]}"}})
                    linked[sk] = pr["number"]
                except Exception as e:
                    log(f"WARN      jira prlink {sk}: {e}")
        target = None
        if pr["merged"] and mine and st != "Done":
            target = ("Done", f"[Sync] merged in PR #{pr['number']} ({pr['url']})")
        elif mine and st in ("Triage", "To Do", "Backlog"):
            target = ("In Progress", f"[Sync] first commit {mine[0]['sha'][:7]} on PR #{pr['number']} ({pr['url']})")
        if target and st != "In Review":
            log(f"{'JIRASUB':9} {sk}: {st} -> {target[0]}")
            if APPLY:
                try:
                    trs = _jira(env, "GET", f"/rest/api/2/issue/{sk}/transitions")["transitions"]
                    tid = next((t["id"] for t in trs if t["to"]["name"].lower() == target[0].lower()), None)
                    if tid:
                        _jira(env, "POST", f"/rest/api/2/issue/{sk}/transitions", {"transition": {"id": tid}})
                        _jira(env, "POST", f"/rest/api/2/issue/{sk}/comment", {"body": target[1]})
                    else:
                        log(f"WARN      jira {sk}: no transition to {target[0]} from {st}")
                except Exception as e:
                    log(f"WARN      jira subtask {sk}: {e}")


def sync_pr_checklist(env, token, state, key, subs, pr):
    """Zero-token: keep a 'Sub-tasks' checklist block in the story PR description (WORKFLOW 2m), so the PR itself shows which
    sub-tasks it covers and Jira links to them. Lives between markers; text outside the markers is never touched."""
    if not pr or not subs or pr["merged"]:
        return
    start, end = "<!-- octriv-subtasks:start -->", "<!-- octriv-subtasks:end -->"
    lines = [start, f"## Sub-tasks of {key} (kept up to date automatically)"]
    for sub in subs:
        sk, st, sm = sub["key"], sub["fields"]["status"]["name"], sub["fields"]["summary"]
        if sm.lstrip().upper().startswith("MANUAL"):
            lines.append(f"- [ ] {sk} {sm[:90]}: manual, Bhushan, after merge ({st})")
        else:
            lines.append(f"- [{'x' if st in ('In Progress', 'Ready for review', 'Done') else ' '}] {sk} {sm[:90]} ({st})")
    lines.append(end)
    block = "\n".join(lines)
    cur = gh_get(token, f"/repos/bhushan-patil-official/{pr['repo']}/pulls/{pr['number']}")
    if not cur:
        return
    body = cur.get("body") or ""
    if start in body and end in body:
        new = body[:body.index(start)] + block + body[body.index(end) + len(end):]
    else:
        new = body.rstrip() + "\n\n" + block + "\n"
    if new == body:
        return
    log(f"{'JIRASUB':9} {key}: update Sub-tasks checklist in PR #{pr['number']}")
    if APPLY:
        _gh(token, "PATCH", f"/repos/bhushan-patil-official/{pr['repo']}/pulls/{pr['number']}", {"body": new})


def sync_jira_status(state):
    """Zero-token mirror of Paperclip status -> Jira status (WORKFLOW.md 2b) plus detection of new human Jira comments.
    The PM LLM is only woken when a human wrote on Jira, or when the WIP limit needs topping up."""
    env = _jira_env()
    if not env:
        return
    import urllib.parse
    rows = psql("""select i.id, i.identifier, i.title, i.status, i.project_id, coalesce(a.name,'') agent, i.completed_at
                   from issues i left join agents a on a.id=i.assignee_agent_id
                   where i.origin_kind='manual' and i.title ~ '\\[(Jira )?(TRAK|CQP|WOR)-[0-9]+\\]' and i.created_at > now() - interval '30 days'
                   and (i.status <> 'done' or i.completed_at > now() - interval '14 days') and i.status <> 'cancelled'""")
    by_key = {}
    for r in rows:
        m = JIRA_KEY_RE.search(r["title"])
        if m:
            by_key.setdefault(m.group(1), []).append(r)
    token = github_token()
    seen = state.setdefault("_jira_seen", {})
    first_run = "_jira_seen_init" not in state
    now_iso = datetime.now(timezone.utc).isoformat()
    for key, rs in by_key.items():
        try:
            j = _jira(env, "GET", f"/rest/api/2/issue/{key}?fields=status,labels,subtasks")["fields"]
        except Exception as e:
            log(f"WARN      jira status {key}: {e}")
            continue
        cur = j["status"]["name"]
        sts = [r["status"] for r in rs]
        open_ = [r for r in rs if r["status"] not in ("done", "cancelled")]
        if not open_ and all(s == "done" for s in sts):
            _p = _pr_for(token, key)
            want = "Done" if (_p is None or _p["merged"]) else ("Ready for review" if _p["open"] else None)
        elif any(r["status"] == "in_progress" or (r["status"] == "in_review" and r["agent"] != "Product Manager") for r in open_):
            want = "In Progress"
        elif any(r["status"] == "in_review" and r["agent"] == "Product Manager" for r in open_):
            want = "Ready for review"
        else:
            want = None
        ident = ", ".join(sorted(r["identifier"] for r in rs))
        move = None
        if cur in ("In Review", "Triage", "Backlog") or want is None or cur == want:
            move = None
        elif want == "Done":
            if cur != "Done" and _pr_merged(token, key):
                move = ("Done", f"[Sync] {ident} done and its PR is merged")
        elif want == "Ready for review":
            if cur in ("To Do", "In Progress"):
                move = ("Ready for review", f"[Sync] {ident}: QA passed, awaiting Bhushan's merge")
        elif want == "In Progress":
            if cur in ("To Do", "Ready for review"):
                move = ("In Progress", f"[Sync] {ident}: work in progress" + (" (back from review: rework)" if cur == "Ready for review" else ""))
        pend = state.setdefault("_jira_pending", {})
        if move:
            if pend.get(key) != move[0] and cur != "To Do" and move[0] != "Done":
                log(f"{'JIRASYNC':9} {key}: {cur} -> {move[0]} wanted, waiting one more cycle (ignores short blips)")
                if APPLY:
                    pend[key] = move[0]
                move = None
            elif APPLY:
                pend.pop(key, None)
        else:
            if APPLY:
                pend.pop(key, None)
        if move:
            tgt, note = move
            log(f"{'JIRASYNC':9} {key}: {cur} -> {tgt}")
            if APPLY:
                try:
                    trs = _jira(env, "GET", f"/rest/api/2/issue/{key}/transitions")["transitions"]
                    tid = next((t["id"] for t in trs if t["to"]["name"].lower() == tgt.lower()), None)
                    if tid:
                        _jira(env, "POST", f"/rest/api/2/issue/{key}/transitions", {"transition": {"id": tid}})
                        _jira(env, "POST", f"/rest/api/2/issue/{key}/comment", {"body": note})
                        if tgt == "Ready for review" and "needs-bhushan" not in j.get("labels", []):
                            _jira(env, "PUT", f"/rest/api/2/issue/{key}", {"update": {"labels": [{"add": "needs-bhushan"}]}})
                        if tgt in ("Done", "In Progress") and "needs-bhushan" in j.get("labels", []):
                            _jira(env, "PUT", f"/rest/api/2/issue/{key}", {"update": {"labels": [{"remove": "needs-bhushan"}]}})
                    else:
                        log(f"WARN      jira {key}: no transition to {tgt} from {cur}")
                except Exception as e:
                    log(f"WARN      jira transition {key}: {e}")
        try:
            if j.get("subtasks"):
                _pr = _pr_for(token, key)
                sync_jira_subtasks(env, token, state, key, j["subtasks"], _pr, own=frozenset(by_key.keys()))
                try:
                    j2 = _jira(env, "GET", f"/rest/api/2/issue/{key}?fields=subtasks")["fields"]["subtasks"]
                    sync_pr_checklist(env, token, state, key, j2, _pr)
                except Exception as e:
                    log(f"WARN      pr checklist {key}: {e}")
        except Exception as e:
            log(f"WARN      jira subtasks {key}: {e}")
        # human comments written on Jira: wake the PM through the Paperclip ticket (an LLM run only when someone actually wrote)
        if open_:
            try:
                cs = _jira(env, "GET", f"/rest/api/2/issue/{key}/comment?orderBy=-created&maxResults=5")["comments"]
            except Exception:
                cs = []
            last = seen.get(key, now_iso if first_run else now_iso)
            fresh = [c for c in cs if c["created"] > last.replace("Z", "") and not c["body"].lstrip().startswith(("[", "ACTION NEEDED", "Product Manager", "PM:", "#", "Merge ", "Recovery")) and "# PM UPDATE" not in c["body"] and "ACTION NEEDED (Bhushan)" not in c["body"][:200]]
            for c in sorted(fresh, key=lambda c: c["created"]):
                log(f"{'JIRACMT':9} {key}: new human comment by {c['author'].get('displayName','?')}")
                if APPLY:
                    tgt_issue = sorted(open_, key=lambda r: r["status"] != "in_review")[0]
                    act([{"op": "comment", "issueId": tgt_issue["id"], "body": f"[Auto] New comment on Jira {key} from {c['author'].get('displayName','a person')}:\n\n> " + c["body"].strip()[:1200].replace("\n", "\n> ") + "\n\nProduct Manager: read it and act per WORKFLOW.md (answer, re-route, or tell the right agent)."}])
            if APPLY:
                seen[key] = max([c["created"] for c in cs] + [last.replace("Z", "")]) if cs else last
    if APPLY:
        state["_jira_seen_init"] = True



WIP_LIMIT = 2
INTAKE_ROUTINE = "a41ebcf1-6528-4c7a-8144-4a418cf5dc40"
PROJECT_JIRA = {"616df63e-ee5d-48c6-9fd2-47268f6ee77b": "CQP", "586e645a-1825-47b3-8cf2-835c902b8dff": "WOR", "bfbaf781-eaae-43d1-961b-0f8edfad88ee": "TRAK"}


def topup_intake(state, env):
    """Zero-token decision: when a project holds fewer than WIP_LIMIT open stories in the agents' hands and Jira has To Do
    Story/Task/Bug tickets that are not imported yet, start the shared intake routine (the only LLM step), at most once per 30 min
    and 4 times a day per project."""
    rows = psql("""select i.title, i.status, coalesce(a.name,'') agent, i.project_id from issues i left join agents a on a.id=i.assignee_agent_id
                   where i.origin_kind='manual' and i.title ~ '\\[(Jira )?(TRAK|CQP|WOR)-[0-9]+\\]' and i.created_at > now() - interval '30 days' and i.status <> 'cancelled'""")
    held, known = {}, set()
    for r in rows:
        m = JIRA_KEY_RE.search(r["title"])
        if not m:
            continue
        known.add(m.group(1))
        # in the agents' hands: not done, and not just waiting for Bhushan (in_review with the PM)
        if r["agent"] and (r["status"] in ("todo", "in_progress", "blocked") or (r["status"] == "in_review" and r["agent"] != "Product Manager")):
            held.setdefault(r["project_id"], set()).add(m.group(1))
    tu = state.setdefault("_topup", {})
    now_t = time.time()
    for pid, prefix in PROJECT_JIRA.items():
        if len(held.get(pid, ())) >= WIP_LIMIT:
            continue
        rec = tu.setdefault(pid, {"last": 0, "day": "", "n": 0})
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if rec["day"] != today:
            rec["day"], rec["n"] = today, 0
        if now_t - rec["last"] < 1800 or rec["n"] >= 4:
            continue
        try:
            res = _jira(env, "GET", "/rest/api/3/search/jql?jql=" + urllib.parse.quote(f'project = {prefix} AND status = "To Do" AND issuetype in (Story, Task, Bug) ORDER BY priority, key') + "&fields=summary&maxResults=20")
        except Exception as e:
            log(f"WARN      topup jira search {prefix}: {e}")
            continue
        todo = [i["key"] for i in res.get("issues", []) if i["key"] not in known]
        if not todo:
            continue
        log(f"{'TOPUP':9} {prefix}: {len(held.get(pid, ()))} open (< {WIP_LIMIT}), {len(todo)} To Do not imported ({', '.join(todo[:3])}...) -> run intake")
        if APPLY:
            act([{"op": "run_routine", "routineId": INTAKE_ROUTINE}])
            rec["last"], rec["n"] = now_t, rec["n"] + 1
        return   # one intake run covers every project


QA_BRANCH = "qa-screenshots"
QA_KEEP_DAYS = 15


def _gh(token, method, path, body=None):
    req = urllib.request.Request("https://api.github.com" + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or "null")


def prune_qa_screenshots(state):
    """Once a day: drop pr-N folders on the qa-screenshots branch older than QA_KEEP_DAYS and squash the branch to one
    commit so the repository does not keep the old images in history. Image URLs use the branch name, so kept folders still work."""
    if time.time() - state.get("_qa_prune", 0) < 86400:
        return
    token = github_token()
    for repo in REPOS:
        full = f"bhushan-patil-official/{repo}"
        head = gh_get(token, f"/repos/{full}/git/ref/heads/{QA_BRANCH}")
        if not head:
            continue
        tree = gh_get(token, f"/repos/{full}/git/trees/{QA_BRANCH}")
        old = []
        for e in (tree or {}).get("tree", []):
            if e["type"] == "tree" and e["path"].startswith("pr-"):
                c = gh_get(token, f"/repos/{full}/commits?sha={QA_BRANCH}&path={e['path']}&per_page=1")
                if c:
                    age = (time.time() - datetime.strptime(c[0]["commit"]["committer"]["date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()) / 86400
                    if age > QA_KEEP_DAYS:
                        old.append(e["path"])
        if not old:
            continue
        ident = {"name": "octriv-sweeper", "email": "sweeper@octriv.invalid"}
        nt = _gh(token, "POST", f"/repos/{full}/git/trees", {"base_tree": tree["sha"], "tree": [{"path": p, "mode": "040000", "type": "tree", "sha": None} for p in old]})
        nc = _gh(token, "POST", f"/repos/{full}/git/commits", {"message": f"qa-screenshots: prune {len(old)} folder(s) older than {QA_KEEP_DAYS} days", "tree": nt["sha"], "parents": [], "author": ident, "committer": ident})
        _gh(token, "PATCH", f"/repos/{full}/git/refs/heads/{QA_BRANCH}", {"sha": nc["sha"], "force": True})
        log(f"{'QAPRUNE':9} {repo}: removed {len(old)} old screenshot folder(s): {', '.join(old)}")
    state["_qa_prune"] = time.time()


CONFLICT_REPOS_DIR = "/var/lib/octriv-sweeper/repos"
CONFLICT_REPORT = "/var/lib/octriv-reports/conflicts.md"


def conflict_info(token, repo, branch, max_chars=3500):
    """Zero tokens: compute a PR's merge conflicts against main on the host (git merge-tree) and return
    (list of conflicted files, trimmed conflict hunks, category). The agent then fixes exactly those hunks instead of exploring."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
               GIT_CONFIG_VALUE_0="Authorization: Basic " + __import__("base64").b64encode(f"x-access-token:{token}".encode()).decode())
    d = f"{CONFLICT_REPOS_DIR}/{repo}.git"
    url = f"https://github.com/bhushan-patil-official/{repo}.git"
    try:
        os.makedirs(CONFLICT_REPOS_DIR, exist_ok=True)
        if not os.path.isdir(d):
            subprocess.run(["git", "clone", "--bare", "-q", url, d], env=env, capture_output=True, timeout=600, check=True)
        subprocess.run(["git", "-C", d, "fetch", "-q", "origin", "+refs/heads/main:refs/heads/main", f"+refs/heads/{branch}:refs/heads/pr-{branch.replace('/', '_')}"], env=env, capture_output=True, timeout=300, check=True)
        local = f"pr-{branch.replace('/', '_')}"
        r = subprocess.run(["git", "-C", d, "merge-tree", "--write-tree", "--name-only", "main", local], capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            return [], "", "clean"
        lines = r.stdout.splitlines()
        tree = lines[0].strip()
        files = []
        for l in lines[1:]:
            if not l.strip():
                break
            files.append(l.strip())
        hunks = []
        for f in files[:6]:
            show = subprocess.run(["git", "-C", d, "show", f"{tree}:{f}"], capture_output=True, text=True, timeout=60).stdout
            hs = re.findall(r"<<<<<<<[^\n]*\n.*?>>>>>>>[^\n]*\n", show, re.S)
            for h in hs[:3]:
                hunks.append(f"--- {f}\n{h[:900]}")
        text = "\n".join(hunks)[:max_chars]
        lock = all(re.search(r"(package-lock\.json|pnpm-lock\.yaml|yarn\.lock)$", f) for f in files)
        cat = "lockfile only" if lock else ("includes a migration" if any("migration" in f.lower() for f in files) else "code")
        return files, text, cat
    except Exception as e:
        log(f"WARN      conflict_info {repo} {branch}: {str(e)[:80]}")
        return None, "", "unknown"


def _git_env(token):
    return dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                GIT_CONFIG_VALUE_0="Authorization: Basic " + __import__("base64").b64encode(f"x-access-token:{token}".encode()).decode(),
                GIT_AUTHOR_NAME="Bhushan Patil", GIT_AUTHOR_EMAIL="97395248+bhushan-patil-official@users.noreply.github.com",
                GIT_COMMITTER_NAME="Bhushan Patil", GIT_COMMITTER_EMAIL="97395248+bhushan-patil-official@users.noreply.github.com")


def auto_resolve(token, repo, branch, key, push):
    """Zero tokens: merge main into an agent branch and resolve conflicts ONLY when every conflict hunk is a pure addition on
    both sides (empty common base: e.g. two sets of new imports or new list entries). Migrations, lockfiles, deletions and
    anything else are left to an agent. The merge commit goes on the PR branch (never main); CI then validates it."""
    d = f"{CONFLICT_REPOS_DIR}/{repo}.git"
    local = f"pr-{branch.replace('/', '_')}"
    wt = f"/var/lib/octriv-sweeper/wt-{repo}-{local}"
    env = _git_env(token)
    def g(*a, check=True):
        return subprocess.run(["git", "-C", wt, *a], env=env, capture_output=True, text=True, timeout=300, check=check)
    try:
        if os.path.exists(wt):
            subprocess.run(["git", "-C", d, "worktree", "remove", "--force", wt], capture_output=True)
        subprocess.run(["git", "-C", d, "worktree", "add", "--force", "--detach", wt, local], env=env, capture_output=True, text=True, timeout=120, check=True)
        m = g("-c", "merge.conflictStyle=diff3", "merge", "main", "--no-commit", "--no-ff", check=False)
        unmerged = g("diff", "--name-only", "--diff-filter=U").stdout.split()
        status = g("status", "--porcelain").stdout.splitlines()
        if any(l[:2] not in ("UU",) for l in status if l[:2] in ("DU", "UD", "AA", "DD", "AU", "UA")):
            return False, "non-additive state (delete/add conflict)"
        for f in unmerged:
            if re.search(r"(migration|package-lock\.json|pnpm-lock\.yaml|yarn\.lock)", f, re.I):
                return False, f"{f}: migration/lockfile left to an agent"
        fixed = []
        for f in unmerged:
            txt = open(f"{wt}/{f}", errors="surrogateescape").read()
            pat = re.compile(r"<<<<<<< [^\n]*\n(.*?)\|\|\|\|\|\|\| [^\n]*\n(.*?)=======\n(.*?)>>>>>>> [^\n]*\n", re.S)
            blocks = pat.findall(txt)
            if not blocks or any(b[1].strip() for b in blocks):
                return False, f"{f}: not purely additive"
            new = pat.sub(lambda mm: mm.group(3) + mm.group(1), txt)   # main's lines first, then the branch's
            if "<<<<<<<" in new or ">>>>>>>" in new:
                return False, f"{f}: markers remain"
            open(f"{wt}/{f}", "w", errors="surrogateescape").write(new)
            g("add", f)
            fixed.append(f)
        msg = f"{key}: merge main into branch (auto-resolved additive conflicts in {', '.join(fixed)})" if fixed else f"{key}: merge main into branch"
        g("commit", "-q", "-m", msg + "\n\nCo-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>")
        if push:
            g("push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return True, ", ".join(fixed) or "clean merge"
    except subprocess.CalledProcessError as e:
        return False, (e.stderr or str(e))[:120]
    except Exception as e:
        return False, str(e)[:120]
    finally:
        subprocess.run(["git", "-C", d, "worktree", "remove", "--force", wt], capture_output=True)


def write_conflict_report(rows):
    os.makedirs(os.path.dirname(CONFLICT_REPORT), exist_ok=True)
    now_s = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    md = [f"# Open PRs that conflict with main", f"_Updated {now_s} UTC (zero-token check by the sweeper)._", ""]
    if not rows:
        md.append("None right now.")
    else:
        md += ["| PR | Ticket | Owner | Files in conflict | Kind | Auto attempts |", "|---|---|---|---|---|---:|"]
        for r in rows:
            md.append(f"| [{r['repo']}#{r['num']}]({r['url']}) | {r['ticket']} | {r['owner']} | {', '.join(r['files'][:4]) or '?'}{' ...' if len(r['files']) > 4 else ''} | {r['kind']} | {r['n']} |")
    open(CONFLICT_REPORT, "w").write("\n".join(md) + "\n")


MERGE_NEXT = "merge-next"


def pr_conflicts(state):
    """Open PRs (any repo, any ticket status) that conflict with main -> the builder who owns the branch resolves them.
    Starts from GitHub's list of OPEN PRs, so a ticket marked done/blocked cannot hide a conflicted PR. No tokens: a PR is
    re-read when main moved, while flagged, and for 3 runs after main moved (GitHub computes `mergeable` lazily and can
    report a stale 'mergeable' for a few minutes). Stops if the hourly GitHub allowance is low."""
    token = github_token()
    if not token:
        return
    rl = gh_get(token, "/rate_limit")
    if rl and rl["resources"]["core"]["remaining"] < 500:
        log("WARN      GitHub rate allowance low, conflict check skipped")
        return
    cf = state.setdefault("_cf", {}); out = []; changed = False; conflict_rows = []
    for repo in REPOS:
        b = gh_get(token, f"/repos/bhushan-patil-official/{repo}/branches/main")
        main = b["commit"]["sha"] if b else None
        prs = gh_get(token, f"/repos/bhushan-patil-official/{repo}/pulls?state=open&per_page=50") if main else None
        if not main or prs is None:
            continue
        open_keys = set()
        try:
            _order = json.load(open("/opt/octriv-ops/merge-order.json")).get(repo, [])   # Bhushan's merge sequence for this repo
        except Exception:
            _order = []
        prs = sorted(prs, key=lambda x: (_order.index(x["number"]) if x["number"] in _order else 999, x["number"]))
        labeled = [x["number"] for x in prs if any(l.get("name") == MERGE_NEXT for l in x.get("labels") or [])]
        want = labeled[0] if labeled else None     # Bhushan's chosen PR; else the lowest-numbered conflicting PR goes first
        chosen = None
        for p in prs:
            num = p["number"]; key = f"{repo}#{num}"; open_keys.add(key)
            rec = dict(cf.get(key) or {})
            if rec.get("dirty") and not rec.get("deferred") and not want and chosen is None:
                chosen = num
            if rec.get("main") != main:
                rec["recheck"] = 3
            if not (rec.get("main") != main or rec.get("dirty") or rec.get("recheck", 0) > 0 or key not in cf):
                continue
            pr = gh_pr(token, repo, num)
            if not pr or pr.get("mergeable") is None:
                continue                      # GitHub still computing: look again next run (main stays unrecorded)
            if pr.get("mergeable_state") != "dirty":
                nr = {"main": main, "dirty": False, "recheck": max(0, rec.get("recheck", 0) - 1)}
                if cf.get(key) != nr:
                    cf[key] = nr; changed = True
                continue
            first = want if want else chosen
            if first is not None and first != num:
                row = {"repo": repo, "num": num, "url": p["html_url"], "ticket": "-", "owner": "-", "files": [], "kind": f"waiting: #{first} goes first", "n": 0}
                if not rec.get("deferred"):
                    log(f"{'CONFLICT':9} {key} conflicts but is held: #{first} is resolved and merged first (no tokens spent)")
                cf[key] = {"main": main, "dirty": True, "deferred": True, "info": row}; changed = True
                continue
            if not want:
                chosen = num
            rec.pop("deferred", None)
            if rec.get("dirty") and rec.get("main") == main and now - rec.get("t", 0) < 6 * 3600:
                continue
            t = (psql(f"""select i.id, i.identifier, i.status, i.assignee_agent_id,
                (select a.id from issue_comments c join agents a on a.id=c.author_agent_id where c.issue_id=i.id and a.name in ('Senior Frontend Engineer','Senior Backend Engineer') order by c.created_at desc limit 1) as builder_id,
                (select a.name from issue_comments c join agents a on a.id=c.author_agent_id where c.issue_id=i.id and a.name in ('Senior Frontend Engineer','Senior Backend Engineer') order by c.created_at desc limit 1) as builder_name
                from issues i where i.id = (select issue_id from issue_comments where body like '%github.com/bhushan-patil-official/{repo}/pull/{num}%' order by created_at desc limit 1)""") or [None])[0]
            if not t:
                log(f"{'CONFLICT':9} {key} conflicts with main but no ticket references it")
                cf[key] = {"main": main, "dirty": True, "n": 1, "t": now}; changed = True
                continue
            br = (p.get("head") or {}).get("ref", "")
            cfiles, chunks, ccat = (None, "", "unknown")
            if br.startswith("agent/"):
                cfiles, chunks, ccat = conflict_info(token, repo, br)
                if ccat == "code":
                    ok_, why_ = auto_resolve(token, repo, br, br.split("/", 1)[1], APPLY)
                    log(f"{'AUTORESOLVE':9} {repo}#{num}: {'resolved without an agent: ' if ok_ else 'needs an agent: '}{why_}")
                    if ok_:
                        cf[key] = {"main": main, "dirty": False, "recheck": 3}; changed = True
                        continue
            conflict_rows.append({"repo": repo, "num": num, "url": p["html_url"], "ticket": t["identifier"], "owner": t["builder_name"] or "?",
                                  "files": cfiles or [], "kind": ccat, "n": rec.get("n", 0) + 1 if rec.get("dirty") else 1})
            n = (rec.get("n", 0) + 1) if rec.get("dirty") else 1
            link = f"https://github.com/bhushan-patil-official/{repo}/pull/{num}"
            if n > 2:
                if rec.get("esc"):
                    continue
                out.append({"op": "comment", "issueId": t["id"], "body": f"ACTION NEEDED (Bhushan): PR #{num} ({link}) still conflicts with main after {n - 1} automatic attempts. Open it on GitHub and resolve the conflicts, or tell me which side should win. You do not need to update this ticket."})
                cf[key] = {"main": main, "dirty": True, "n": n, "t": now, "esc": True}; changed = True
                log(f"{'CONFLICT':9} {t['identifier']}: PR #{num} still conflicting -> ACTION NEEDED")
                continue
            who = t["builder_id"] or t["assignee_agent_id"]
            body = (f"[Auto] PR #{num} ({link}) now conflicts with main (another PR was merged). {t['builder_name'] or 'Builder'}, please resolve it: "
                    "merge or rebase main into your branch, resolve the conflicts keeping BOTH sides' intent, run lint, typecheck, tests and build, push (use --force-with-lease only on your own branch if you rebased; never touch main), "
                    "and comment what you changed. If a conflict touches code outside this ticket's change, auth, payments or a migration, do not guess: ask the Staff Engineer for a one-line decision. "
                    "After a non-trivial resolution hand the PR to QA again; a lockfile-only resolution can go straight back to Ready for review." +
                    (f"\n\nPre-computed for you (do not re-explore the repo): conflicted files = {', '.join(cfiles)}.\n```\n{chunks}\n```\nRun `git fetch origin && git merge origin/main`, fix ONLY these hunks, run only the tests of the touched packages, push." if cfiles and chunks else ""))
            if not who:     # the owning ticket is parked with a person / has no builder comments: open a fresh ticket for the right builder
                backend_only = bool(cfiles) and all(f.startswith(("apps/api/", "packages/")) for f in cfiles)
                ag = psql(f"select id from agents where name='{'Senior Backend Engineer' if backend_only else 'Senior Frontend Engineer'}'")
                tk = psql(f"select project_id, title from issues where id='{t['id']}'")
                km = JIRA_KEY_RE.search(tk[0]["title"]) if tk else None
                if ag and tk:
                    out.append({"op": "create_issue", "companyId": COMPANY, "title": f"[{km.group(1) if km else t['identifier']}] Resolve main conflict on PR #{num}", "projectId": tk[0]["project_id"],
                                "assigneeAgentId": ag[0]["id"], "status": "todo", "priority": "high", "idempotencyKey": f"cf-{repo}-{num}-{main[:8]}", "description": body})
                    cf[key] = {"main": main, "dirty": True, "n": n, "t": now, "info": conflict_rows[-1] if conflict_rows else None}; changed = True
                    log(f"{'CONFLICT':9} {t['identifier']}: PR #{num} conflicts with main, ticket is parked -> new ticket for {'Backend' if backend_only else 'Frontend'}")
                    continue
            reopen = t["status"] in ("done", "cancelled", "blocked", "backlog")
            if who and (reopen or who != t["assignee_agent_id"]):
                out.append({"op": "assign", "issueId": t["id"], "agentId": who, "status": "todo" if reopen else "todo"})
            out.append({"op": "comment", "issueId": t["id"], "body": body})
            cf[key] = {"main": main, "dirty": True, "n": n, "t": now, "info": conflict_rows[-1] if conflict_rows else None}; changed = True
            log(f"{'CONFLICT':9} {t['identifier']} ({t['status']}): PR #{num} conflicts with main -> {t['builder_name'] or 'assignee'}{' (reopened)' if reopen else ''}")
        for k in [k for k in cf if k.startswith(repo + "#") and k not in open_keys]:
            cf.pop(k); changed = True
    try:
        write_conflict_report([v.get("info") or {"repo": k.split("#")[0], "num": k.split("#")[1], "url": f"https://github.com/bhushan-patil-official/{k.split('#')[0]}/pull/{k.split('#')[1]}",
                                  "ticket": "?", "owner": "?", "files": [], "kind": "?", "n": v.get("n", 1)} for k, v in cf.items() if v.get("dirty")])
    except Exception as e:
        log(f"WARN      conflict report: {e}")
    if out and APPLY:
        res = act(out)
        log(f"{'APPLY':9} CONFLICT {len(out)} action(s), {sum(1 for x in res if x.get('http', 500) >= 300)} failed")
    if changed and APPLY:
        json.dump(state, open(STATE, "w"))

CHAIN_FILE = "/opt/octriv-ops/provider-chain.json"

CI_FIX_MAX = 3   # automatic fix tickets per PR before it goes to Bhushan


def _ci_state(token, repo, sha):
    """("green"|"red"|"pending"|"billing"|"none", [failing job names]) for the GitHub Actions checks of one commit."""
    cr = gh_get(token, f"/repos/{GH_OWNER}/{repo}/commits/{sha}/check-runs?per_page=50") or {}
    runs = [c for c in cr.get("check_runs", []) if (c.get("app") or {}).get("slug") == "github-actions"]
    if not runs:
        return "none", []
    if any(c.get("status") != "completed" for c in runs):
        return "pending", []
    bad = [c for c in runs if c.get("conclusion") in ("failure", "timed_out")]
    if not bad:
        return "green", []
    ann = gh_get(token, f"/repos/{GH_OWNER}/{repo}/check-runs/{bad[0]['id']}/annotations") or []
    if any(BILLING_MSG in (a.get("message") or "") for a in ann):
        return "billing", []
    return "red", [c["name"] for c in bad]


def ci_fix_loop(state):
    """Agents keep working until CI is green, without looping: when an agent PR's CI is red for a real reason (not billing), open ONE fix
    ticket for its builder (once per pushed commit, at most CI_FIX_MAX per PR); after that the PR goes to Bhushan. Zero tokens to detect."""
    token = github_token()
    if not token or state.get("_billing", {}).get("active"):
        return
    cs = state.setdefault("_ci", {}); owner_user = json.load(open(CHAIN_FILE))["alert_user_id"]; out = []
    for repo in REPOS:
        for p in gh_get(token, f"/repos/{GH_OWNER}/{repo}/pulls?state=open&per_page=50") or []:
            ref, num, sha = p["head"]["ref"], p["number"], p["head"]["sha"]
            if not ref.startswith("agent/") or p.get("draft"):
                continue
            if (datetime.now(timezone.utc) - datetime.fromisoformat(p["updated_at"].replace("Z", "+00:00"))).days > 14:
                continue                      # dormant PR: do not wake agents on old work
            key = f"{repo}#{num}"; rec = cs.setdefault(key, {"attempts": 0, "sha": None})
            if rec["sha"] == sha:
                continue
            st, bad = _ci_state(token, repo, sha)
            if st != "red":
                continue
            open_fix = psql(f"select 1 x from issues where title like '%Fix red CI on PR #{num}%' and status in ('todo','in_progress','in_review','blocked') limit 1")
            if open_fix:
                continue
            rows = psql(f"""select i.id, i.identifier, i.project_id, i.title,
                (select a.id from issue_comments c join agents a on a.id=c.author_agent_id where c.issue_id=i.id and a.name in ('Senior Frontend Engineer','Senior Backend Engineer') order by c.created_at desc limit 1) builder_id
                from issues i where i.id = (select issue_id from issue_comments where body like '%github.com/{GH_OWNER}/{repo}/pull/{num}%' order by created_at desc limit 1)""")
            t = rows[0] if rows else None
            if not t:
                continue
            km = JIRA_KEY_RE.search(t["title"] or "")
            tag = f"[{km.group(1)}]" if km else f"[{t['identifier']}]"
            if rec["attempts"] >= CI_FIX_MAX:
                if not rec.get("esc"):
                    rec["esc"] = True
                    out.append({"op": "create_issue", "companyId": COMPANY, "assigneeUserId": owner_user, "priority": "high", "status": "todo", "idempotencyKey": f"ci-esc-{repo}-{num}",
                                "title": f"ACTION NEEDED (Bhushan): {tag} PR #{num} still has red CI after {CI_FIX_MAX} automatic fix attempts",
                                "description": f"PR https://github.com/{GH_OWNER}/{repo}/pull/{num} still fails: {', '.join(bad)}. Agents stopped to avoid a loop. Decide: fix by hand, change the approach, or close."})
                    log(f"{'CIFIX':9} {key}: {CI_FIX_MAX} attempts used, still red -> ACTION NEEDED")
                    if APPLY:
                        try:
                            sys.path.insert(0, "/opt/octriv-ops"); import notify
                            notify.notify(f"PR #{num} ({repo}) still has red CI after {CI_FIX_MAX} automatic fix attempts. Agents stopped. https://github.com/{GH_OWNER}/{repo}/pull/{num}", "critical")
                        except Exception:
                            pass
                rec["sha"] = sha
                continue
            backend = any(x.startswith(("RLS", "Backend", "backend")) for x in bad) or "RLS" in " ".join(bad)
            ag = t["builder_id"] or (psql(f"select id from agents where name='{'Senior Backend Engineer' if backend else 'Senior Frontend Engineer'}'") or [{}])[0].get("id")
            if not ag:
                continue
            rec["attempts"] += 1; rec["sha"] = sha
            out.append({"op": "create_issue", "companyId": COMPANY, "projectId": t["project_id"], "assigneeAgentId": ag, "status": "todo", "priority": "high",
                        "idempotencyKey": f"cifix-{repo}-{num}-{sha[:8]}", "title": f"{tag} Fix red CI on PR #{num} (attempt {rec['attempts']}/{CI_FIX_MAX})",
                        "description": f"CI is red on PR #{num} (https://github.com/{GH_OWNER}/{repo}/pull/{num}, branch {ref}, commit {sha[:8]}). Failing jobs: {', '.join(bad)}.\n\n"
                        "Read the real error first: `gh run list --branch <branch> -L 1` then `gh run view <id> --log-failed | tail -80`. Fix the cause on the SAME branch (no new PR), push, then wait for CI to finish "
                        "and confirm every job is green with `gh run list --branch <branch> -L 3 --json databaseId,headSha,status,conclusion` then `gh run view <id> --json jobs` (`gh pr checks` always returns 403 with our token: do not use it). Do not guess: if the failure is not from this PR's change (for example a broken main), say so in a comment and stop. "
                        f"You have {CI_FIX_MAX - rec['attempts']} more automatic attempt(s) after this one; after that Bhushan decides. When CI is green, hand the PR back to QA with the exact green commit."})
            log(f"{'CIFIX':9} {key}: red ({', '.join(b[:18] for b in bad)}) -> fix ticket attempt {rec['attempts']}/{CI_FIX_MAX}")
    if out and APPLY:
        res = act(out); log(f"{'APPLY':9} CIFIX {len(out)} action(s), {sum(1 for x in res if x.get('http', 500) >= 300)} failed")
    if APPLY:
        json.dump(state, open(STATE, "w"))


def _ci_excerpt(token, repo, job_id, maxlines=28):
    """Short, secret-redacted failure text from one failed job log (the agents' own token cannot read check runs)."""
    try:
        log_ = subprocess.run(["curl", "-sL", "-m", "60", "-H", f"Authorization: Bearer {token}",
                               f"https://api.github.com/repos/{GH_OWNER}/{repo}/actions/jobs/{job_id}/logs"], capture_output=True, text=True, timeout=90).stdout
    except Exception:
        return ""
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", re.sub(r"^\S+Z ", "", l)) for l in log_.splitlines()]
    hits = [i for i, l in enumerate(lines) if re.search(r"(^| )(FAIL|AssertionError|Error:|error TS|\u2716|\u00d7)|##\[error\]", l)]
    if not hits:
        seg = lines[-maxlines:]
    else:
        a = max(0, hits[0] - 3); seg = lines[a:a + maxlines]
    txt = "\n".join(x[:200] for x in seg)
    return re.sub(r"(?i)((?:secret|password|key|token|master)[A-Z_]*[:=]\s*)\S+", r"\1<hidden>", txt)[:3500]


def ci_report(state):
    """The agents' token cannot read check runs, so the host (full-read token) reports CI itself: once per pushed commit, when every
    GitHub Actions job has finished, it comments the per-job result (and, if red, the failure text) on the PR's open tickets, and tells
    Slack when it is red. Agents then act on facts, not on a 403. Zero tokens."""
    token = github_token()
    if not token or state.get("_billing", {}).get("active"):
        return
    rep = state.setdefault("_cireport", {}); n_done = 0
    for repo in REPOS:
        for p in gh_get(token, f"/repos/{GH_OWNER}/{repo}/pulls?state=open&per_page=50") or []:
            ref, num, sha = p["head"]["ref"], p["number"], p["head"]["sha"]
            if not ref.startswith("agent/") or p.get("draft"):
                continue
            if (datetime.now(timezone.utc) - datetime.fromisoformat(p["updated_at"].replace("Z", "+00:00"))).days > 14:
                continue
            key = f"{repo}#{num}"
            if rep.get(key) == sha:
                continue
            st, bad = _ci_state(token, repo, sha)
            if st not in ("green", "red"):
                continue
            cr = (gh_get(token, f"/repos/{GH_OWNER}/{repo}/commits/{sha}/check-runs?per_page=50") or {}).get("check_runs", [])
            runs = [c for c in cr if (c.get("app") or {}).get("slug") == "github-actions"]
            table = "\n".join(f"- {c['name']}: **{c.get('conclusion')}**" for c in runs)
            m = JIRA_KEY_RE.search(f"[{ref.split('/')[-1]}]") or re.search(r"((?:CQP|TRAK|WOR)-\d+)", ref)
            jira = m.group(1) if m else None
            url = f"https://github.com/{GH_OWNER}/{repo}/pull/{num}"
            excerpt = ""
            if st == "red":
                first = next((c for c in runs if c.get("conclusion") in ("failure", "timed_out")), None)
                if first:
                    excerpt = _ci_excerpt(token, repo, first["id"])
            body = (f"## CI result for PR #{num} at `{sha[:7]}`: {'GREEN' if st == 'green' else 'RED'} (verified by the host from GitHub)\n\n{table}\n\n"
                    + ("CI is green on the current head commit. QA/Staff: you do not need a human to confirm CI; judge the acceptance criteria and approve or hold on those.\n"
                       if st == "green" else
                       f"First failing job: **{bad[0]}**. Failure text (redacted):\n```\n{excerpt}\n```\nFix the cause on the same branch and push; do not skip or weaken tests. Your own token cannot read checks, this comment is the CI source of truth for this commit.\n"))
            tickets = psql(f"""select id, identifier from issues where company_id='{COMPANY}' and title ~ '\\[{jira}\\]' and status in ('in_progress','in_review','todo','blocked')
                              and assignee_agent_id is not null and hidden_at is null order by created_at desc limit 3""") if jira else []
            log(f"{'CIREPORT':9} {key} {sha[:7]}: {st} -> {len(tickets)} ticket(s)")
            if not APPLY:
                continue
            acts = [{"op": "comment", "issueId": t["id"], "body": body} for t in tickets]
            if acts:
                act(acts)
            if st == "red":
                try:
                    sys.path.insert(0, "/opt/octriv-ops"); import notify
                    notify.notify(f"CI is RED on {jira or ref} (PR #{num}, {repo}, {sha[:7]}): {', '.join(bad)}. Agents were given the failure text and will fix it. {url}" + (f" | https://octriv.atlassian.net/browse/{jira}" if jira else ""), "warning")
                except Exception:
                    pass
            rep[key] = sha; n_done += 1
    if APPLY and n_done:
        json.dump(state, open(STATE, "w"))


REPAIR_MAX = 3   # automatic resumes per ticket before it is escalated to Bhushan


def repair_resume(state):
    """Paperclip's own "disposition repair exhausted" block parks an agent ticket as blocked for a board decision, and nothing ever
    wakes it (this stalled CQP-207 for 10 hours). Resume it with an explicit board decision, at most REPAIR_MAX times per ticket;
    after that, alert. Zero tokens to detect."""
    rows = psql(f"""select i.id, i.identifier, i.assignee_agent_id, left(i.title,60) as title, (select a.name from agents a where a.id=i.assignee_agent_id) as agent
        from issues i where i.company_id='{COMPANY}' and i.status='blocked' and i.assignee_agent_id is not null and i.hidden_at is null
        and i.updated_at < now() - interval '15 minutes'
        and (select c.body from issue_comments c where c.issue_id=i.id order by c.created_at desc limit 1) ~ 'unchanged_source_state_exhausted|disposition repair'""")
    rs = state.setdefault("_repair", {}); out = []
    for r in rows:
        rec = rs.setdefault(r["identifier"], {"n": 0})
        if rec["n"] >= REPAIR_MAX:
            if not rec.get("alerted"):
                rec["alerted"] = True
                alert(f"{r['identifier']} ({r['agent']}) was auto-resumed {REPAIR_MAX} times and keeps hitting Paperclip's repair block. Needs a human look: {r['title']}", "critical")
            continue
        rec["n"] += 1
        log(f"{'REPAIR':9} {r['identifier']} ({r['agent']}): repair-exhausted block -> resume {rec['n']}/{REPAIR_MAX}")
        if APPLY:
            try:
                sys.path.insert(0, "/opt/octriv-ops"); import notify
                _j = re.search(r"\[((?:CQP|TRAK|WOR)-\d+)\]", r["title"] or ""); _jk = _j.group(1) if _j else None
                notify.notify(f"{(_jk + ' (' + r['identifier'] + ')') if _jk else r['identifier']} ({r['agent']}) was stuck on Paperclip's repair block; auto-resumed it ({rec['n']}/{REPAIR_MAX}). {r['title']} https://paperclip.octriv.com/OCTPC/issues/{r['identifier']}" + (f" | https://octriv.atlassian.net/browse/{_jk}" if _jk else ""), "info")
            except Exception:
                pass
        out += [{"op": "comment", "issueId": r["id"], "body": f"## Board decision (automatic, resume {rec['n']}/{REPAIR_MAX})\n\nPaperclip's disposition repair gave up on this ticket (unchanged_source_state_exhausted) and parked it as blocked for a board decision. Decision: keep going, you are still the owner. Read your last comment, do the next step it names, and end this run with a comment that names who acts next (not a silent wait). No timers or sleeps; do not run DB-backed or e2e tests locally. If you are truly blocked on someone else, say who and what you need in one comment."},
                {"op": "assign", "issueId": r["id"], "agentId": r["assignee_agent_id"], "status": "todo"}]
    if out and APPLY:
        res = act(out); log(f"{'APPLY':9} REPAIR {len(out)//2} ticket(s), {sum(1 for x in res if x.get('http', 500) >= 300)} failed")
    if APPLY:
        json.dump(state, open(STATE, "w"))


BILLING_GUARD_ENABLED = True    # credits are back: detect a billing block so agents never loop on it
BILLING_MSG = "recent account payments have failed"
BILLING_REPORT = "/var/lib/octriv-reports/ci-billing.md"
GH_OWNER = "bhushan-patil-official"


def _billing_hit(token, repo, sha):
    """Look at one commit's checks. True = GitHub refused to start the jobs (account billing / spending limit),
    "ok" = a check really ran and passed, False = a check really ran and failed, None = nothing decided yet."""
    cr = gh_get(token, f"/repos/{GH_OWNER}/{repo}/commits/{sha}/check-runs?per_page=30") or {}
    runs = [c for c in cr.get("check_runs", []) if c.get("app", {}).get("slug") == "github-actions" or "github" in str(c.get("app", {}).get("slug", ""))]
    for c in runs:
        if c.get("conclusion") == "failure":
            ann = gh_get(token, f"/repos/{GH_OWNER}/{repo}/check-runs/{c['id']}/annotations") or []
            return any(BILLING_MSG in (a.get("message") or "") for a in ann) or False
    if any(c.get("conclusion") == "success" for c in runs):
        return "ok"
    return None


def ci_billing_guard(state):
    """GitHub Actions refuses to start jobs when the account has a billing problem, so every CI run on every branch fails at once,
    with no steps. Agents must not treat that as a code failure and loop on it. Zero tokens: when a PR is blocked this way, its ticket is
    parked with Bhushan (comment says do not retry), new intake pauses, and once an hour one failed job is re-run as a probe. When CI
    starts running again the parked tickets go back to their agents."""
    token = github_token()
    if not token:
        return
    bs = state.setdefault("_billing", {"active": False, "parked": {}, "shas": {}, "probe": 0, "alerted": 0})
    owner_user = json.load(open(CHAIN_FILE))["alert_user_id"]
    if not BILLING_GUARD_ENABLED:                   # Bhushan: ignore CI / build / deploy failures while the GitHub credits are out
        acts = []
        for iid, pk in list(bs["parked"].items()):
            cur = psql(f"select assignee_user_id from issues where id='{iid}'")
            if cur and cur[0]["assignee_user_id"] == owner_user:
                acts.append({"op": "assign", "issueId": iid, "agentId": pk["agent"], "status": "todo"})
                acts.append({"op": "comment", "issueId": iid, "body": "[Auto] Bhushan: ignore failed CI, builds and deploys for now (GitHub credits are out). Do not wait for, monitor or retry CI. "
                             "Verify locally (unit tests, typecheck), note 'CI not run: billing' in the PR, and carry on with the normal hand-off."})
            bs["parked"].pop(iid, None)
        bs["active"] = False
        try:
            open(BILLING_REPORT, "w").write("# CI billing block (GitHub Actions)\n\nGuard is OFF by Bhushan's decision: failed CI/builds/deploys are ignored while credits are out. Agents continue without CI.\n")
        except Exception:
            pass
        if acts and APPLY:
            act(acts); log(f"{'BILLING':9} guard is off: returned {len(acts) // 2} parked ticket(s) to their agents")
        if APPLY:
            json.dump(state, open(STATE, "w"))
        return
    hits, targets_all = [], 0
    for repo in REPOS:
        b = gh_get(token, f"/repos/{GH_OWNER}/{repo}/branches/main")
        targets = [(None, "main", b["commit"]["sha"])] if b else []
        for p in gh_get(token, f"/repos/{GH_OWNER}/{repo}/pulls?state=open&per_page=50") or []:
            if "dependabot" not in p["user"]["login"]:
                targets.append((p["number"], p["head"]["ref"], p["head"]["sha"]))
        for num, ref, sha in targets:
            targets_all += 1
            key = f"{repo}@{sha[:10]}"
            if bs["shas"].get(key) in (None, "pending"):
                bs["shas"][key] = _billing_hit(token, repo, sha)
            if bs["shas"].get(key) is True:
                hits.append((repo, num, ref, sha))
    for k in list(bs["shas"]):                      # keep the cache small
        if len(bs["shas"]) > 200:
            bs["shas"].pop(k)
    actions = []
    if hits:
        if not bs["active"]:
            bs["active"] = True; bs["since"] = int(time.time())
            alert(f"CI BILLING: GitHub Actions refuses to start jobs ({', '.join(sorted({h[0] for h in hits}))}): account payment/spending limit. Agents are told not to retry.", "critical")
            actions.append({"op": "create_issue", "companyId": COMPANY, "assigneeUserId": owner_user, "priority": "critical", "status": "todo",
                            "idempotencyKey": f"ci-billing-{time.strftime('%Y%m%d', time.gmtime())}",
                            "title": "ACTION NEEDED (Bhushan): GitHub Actions is blocked by billing, CI cannot run",
                            "description": "GitHub refuses to start workflow jobs: 'recent account payments have failed or your spending limit needs to be increased'. "
                                           "Fix it in GitHub (Settings > Billing and plans > spending limit / payment method). The sweeper then re-runs CI itself and "
                                           "returns the parked tickets to their agents. Until then no agent is working on red CI."})
        for repo, num, ref, sha in hits:
            if not (num and ref.startswith("agent/")):
                continue
            rows = psql(f"""select i.id, i.identifier, i.status, i.assignee_agent_id,
                exists(select 1 from heartbeat_runs r where r.status in ('running','queued') and r.context_snapshot->>'issueId'=i.id::text) busy
                from issues i where i.id = (select issue_id from issue_comments where body like '%github.com/{GH_OWNER}/{repo}/pull/{num}%' order by created_at desc limit 1)""")
            t = rows[0] if rows else None
            if t and t["id"] not in bs["parked"] and t["assignee_agent_id"] and t["status"] in ("todo", "in_progress", "in_review", "blocked") and not t["busy"]:
                bs["parked"][t["id"]] = {"agent": t["assignee_agent_id"], "key": t["identifier"], "pr": f"{repo}#{num}"}
                actions.append({"op": "comment", "issueId": t["id"], "body": f"ACTION NEEDED (Bhushan): CI on PR #{num} cannot run. GitHub refuses to start the jobs ('recent account payments have failed or your "
                                f"spending limit needs to be increased'), so every check fails with no steps. This is billing, not our code. **Agents: do not retry, re-push, re-run or rework "
                                "this ticket.** The sweeper re-runs CI once billing is fixed and then returns this ticket."})
                actions.append({"op": "assign_user", "issueId": t["id"], "userId": owner_user, "status": "in_review"})
                log(f"{'BILLING':9} {t['identifier']}: PR {repo}#{num} blocked by GitHub billing -> parked with Bhushan")
        if time.time() - bs["probe"] > 3600:        # one failed job per hit repo, so we notice when billing works again
            bs["probe"] = time.time()
            for repo, num, ref, sha in hits[:4]:
                try:
                    rr = (gh_get(token, f"/repos/{GH_OWNER}/{repo}/actions/runs?head_sha={sha}&per_page=5") or {}).get("workflow_runs", [])
                    if rr and APPLY:
                        _gh(token, "POST", f"/repos/{GH_OWNER}/{repo}/actions/runs/{rr[0]['id']}/rerun-failed-jobs", {})
                    bs["shas"].pop(f"{repo}@{sha[:10]}", None)
                except Exception as e:
                    log(f"WARN      billing probe {repo}: {e}")
    elif bs["active"]:
        bs["active"] = False
        log(f"{'BILLING':9} GitHub Actions runs again: returning {len(bs['parked'])} parked ticket(s) to their agents")
        for iid, pk in list(bs["parked"].items()):
            cur = psql(f"select assignee_user_id from issues where id='{iid}'")
            if cur and cur[0]["assignee_user_id"] == owner_user:
                actions.append({"op": "assign", "issueId": iid, "agentId": pk["agent"], "status": "todo"})
                actions.append({"op": "comment", "issueId": iid, "body": f"[Auto] GitHub Actions runs again and CI was re-run on {pk['pr']}. Continue where you stopped: check the PR's checks and carry on with the normal flow."})
            bs["parked"].pop(iid, None)
    try:
        body = ["# CI billing block (GitHub Actions)", f"_Updated {time.strftime('%Y-%m-%d %H:%M', time.gmtime())} UTC (zero-token check by the sweeper)._", ""]
        body += (["**BLOCKED.** GitHub refuses to start CI jobs on: " + ", ".join(sorted({f'{h[0]} ({h[2]})' for h in hits})) + ".", "",
                  "Fix: GitHub > Settings > Billing and plans (payment method / spending limit). The sweeper re-runs CI hourly and returns parked tickets by itself.", "",
                  "Parked with you: " + (", ".join(v["key"] for v in bs["parked"].values()) or "none")] if bs["active"] else ["CI runs normally. No billing block."])
        open(BILLING_REPORT, "w").write("\n".join(body) + "\n")
    except Exception as e:
        log(f"WARN      billing report: {e}")
    if actions and APPLY:
        res = act(actions)
        log(f"{'APPLY':9} BILLING {len(actions)} action(s), {sum(1 for x in res if x.get('http', 500) >= 300)} failed")
    if APPLY:
        json.dump(state, open(STATE, "w"))



def alert(msg, level="warning"):
    try:
        with open(ALERTS, "a") as f:
            f.write(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}\n")
    except Exception:
        pass
    try:
        sys.path.insert(0, "/opt/octriv-ops"); import notify; notify.notify(msg, level)
    except Exception:
        pass
    log(f"ALERT     {msg}")


def provider_failover(state):
    """An agent stuck in 'error' because its model backend keeps failing: switch it to the next model in the chain and
    re-wake its stuck ticket. If every model in the chain has failed, alert Bhushan (alerts log + an ACTION NEEDED ticket
    assigned to him). After a quiet period the agent is moved back to its original model."""
    cfg = json.load(open(CHAIN_FILE))
    chain = cfg["fallback_models"]
    pf = state.setdefault("_pf", {})
    rows = psql(f"""select a.id, a.name, a.adapter_config->>'model' as model,
        (select count(*) from heartbeat_runs r where r.agent_id=a.id and r.status='failed' and r.error_code='adapter_failed'
           and r.created_at > now() - interval '{int(cfg['window_min'])} minutes') as fails,
        (select count(*) from heartbeat_runs r where r.agent_id=a.id and r.status='succeeded'
           and r.created_at > now() - interval '{int(cfg['window_min'])} minutes') as oks,
        (select i.id from issues i where i.assignee_agent_id=a.id and i.status in ('blocked','in_progress','todo')
           order by i.updated_at desc limit 1) as ticket
        from agents a where a.status='error' and a.name not like '%(retired)%'""")
    broken = [r for r in rows if r["fails"] >= cfg["min_failures"] and r["oks"] == 0]
    actions = []
    for r in broken:
        e = pf.setdefault(r["id"], {"primary": r["model"], "tried": [], "alerted": 0, "t": 0})
        if now - e["t"] > cfg["retry_after_hours"] * 3600:
            e["tried"] = []
        if r["model"] not in e["tried"]:
            e["tried"].append(r["model"])
        if now - e.get("step", 0) < 20 * 60:
            continue
        nxt = next((m for m in chain if m not in e["tried"]), None)
        if nxt:
            log(f"{'FAILOVER':9} {r['name']}: {r['model']} keeps failing -> {nxt}")
            actions.append({"op": "agent_model", "agentId": r["id"], "model": nxt})
            if r["ticket"]:
                actions += [{"op": "comment", "issueId": r["ticket"], "body": f"[Auto-recovery] {r['name']}: model {r['model']} kept failing (adapter error); switched to {nxt}. Please continue."},
                            {"op": "assign", "issueId": r["ticket"], "agentId": r["id"], "status": "todo"}]
            e["step"] = now
            e["t"] = now
        elif now - e["alerted"] > cfg["retry_after_hours"] * 3600:
            msg = f"{r['name']} cannot run: every model in the chain {chain} failed within {cfg['retry_after_hours']}h. Last model {r['model']}."
            alert(msg, "critical")
            actions.append({"op": "create_issue", "companyId": COMPANY, "assigneeUserId": cfg["alert_user_id"], "priority": "critical",
                            "title": f"ACTION NEEDED (Bhushan): {r['name']} cannot run on any model",
                            "description": msg + "\n\nThe sweeper tried every model in /opt/octriv-ops/provider-chain.json. Check the Cursor dashboard and status page; add a provider to the chain if needed.",
                            "idempotencyKey": f"pf-alert-{r['id']}-{time.strftime('%Y%m%d%H', time.gmtime(now))}"})
            e["alerted"] = now
    if len(broken) >= 2:
        key = "_pf_wide"
        if now - state.get(key, 0) > cfg["retry_after_hours"] * 3600:
            alert(f"{len(broken)} agents are failing at the same time ({', '.join(r['name'] for r in broken)}): likely a provider-wide outage", "critical")
            state[key] = now
    # fail back: an agent on a fallback model with no failures for a long time returns to its original model
    for aid, e in list(pf.items()):
        if e.get("step") and now - e["step"] > cfg["failback_after_hours"] * 3600 and e["primary"]:
            ok = psql(f"""select count(*) as n from heartbeat_runs where agent_id='{aid}' and status='failed' and error_code='adapter_failed'
                          and created_at > now() - interval '{int(cfg['failback_after_hours'])} hours'""")
            cur = psql(f"select adapter_config->>'model' as m, status from agents where id='{aid}'")
            if ok and ok[0]["n"] == 0 and cur and cur[0]["status"] != "error" and cur[0]["m"] != e["primary"]:
                log(f"{'FAILBACK':9} agent {aid}: {cur[0]['m']} -> {e['primary']}")
                actions.append({"op": "agent_model", "agentId": aid, "model": e["primary"]})
            pf.pop(aid, None)
    if actions:
        if APPLY:
            res = act(actions)
            log(f"{'FAILOVER':9} applied {len(actions)} action(s): {[x.get('http', x.get('error')) for x in res]}")
        else:
            log(f"{'FAILOVER':9} dry-run: {len(actions)} action(s) planned")


def main():
    try:
        urllib.request.urlopen("https://paperclip.octriv.com/api/health", timeout=15)
    except Exception as e:
        log(f"SKIP server health check failed: {e}")
        return
    state = load_state()
    rows = psql(CANDIDATES)
    actions, plan = [], []

    def history(iid):
        return [t for t in state.get(iid, []) if now - t < 86400]

    def allowed(iid, cooldown_s):
        h = history(iid)
        return not h or now - max(h) > cooldown_s

    # Tickets that were already rotting before the escalation rule existed are grandfathered (they need one human decision);
    # anything that rots from now on is escalated to Bhushan after 7 idle days instead of sitting in the queue.
    if "_stale_ignore" not in state:
        state["_stale_ignore"] = [r["identifier"] for r in rows if r["idle_min"] > 14 * 1440]
    stale_ignore = set(state["_stale_ignore"])
    agent_ids = {a["name"]: a["id"] for a in psql("select id, name from agents")}
    try:
        owner_user = json.load(open(CHAIN_FILE))["alert_user_id"]
    except Exception:
        owner_user = None

    for r in rows:
        iid = r["id"]
        h = history(iid)
        if (owner_user and r["idle_min"] > 7 * 1440 and not r["live_run"] and r["identifier"] not in stale_ignore and allowed(iid, 86400)):
            plan.append((iid, r["identifier"], "owner_escalate", f"agent-owned and idle {r['idle_min'] / 1440:.0f} days"))
            continue
        # A builder wrote "ready for Staff/QA" in a comment but never reassigned the ticket: nobody is woken. Do the hand-off.
        if (not r["live_run"] and not r["live_wake"] and r["idle_min"] > 20 and r["last_by_agent"] == r["agent_id"]
                and r["status"] in ("in_review", "in_progress") and r["agent"] in ("Senior Frontend Engineer", "Senior Backend Engineer")):
            m = re.search(r"ready for (staff|qa)\b|for (staff|qa) review|hand(?:ing|ed)? (?:it )?(?:off )?to (staff|qa)\b|\b(staff|qa) review\b", r["last_body"], re.I)
            if m and allowed(iid, COOLDOWN_MIN * 60):
                who = next(g for g in m.groups() if g).lower()
                target = "Staff Engineer" if who == "staff" else "QA Engineer"
                if target in agent_ids:
                    plan.append((iid, r["identifier"], "handoff:" + target, f"{r['agent']} wrote 'ready for {who}' but kept the ticket for {r['idle_min']:.0f} min"))
                    continue
        if r["status"] == "blocked":
            sysmsg = r["last_by_agent"] is None and "blocked" in r["last_body"].lower() and ("No live execution path" in r["last_body"] or "Moving it to `blocked`" in r["last_body"])
            if sysmsg and not r["open_blockers"] and r["idle_min"] > 5 and allowed(iid, BLOCKED_COOLDOWN_H * 3600):
                plan.append((iid, r["identifier"], "unblock", f"blocked by Paperclip, no open blockers, idle {r['idle_min']:.0f} min"))
            continue
        stale = (not r["live_run"] and not r["live_wake"] and not r["ran_since"] and (not r["agent_busy"] or r["idle_min"] > BUSY_GRACE_MIN) and not r["open_blockers"]
                 and r["idle_min"] > STALE_MIN and r["last_by_agent"] != r["agent_id"])
        if not stale:
            continue
        if len(h) >= MAX_PER_DAY:
            esc = state.setdefault("_escalated", {})
            if now - esc.get(iid, 0) > 86400:       # once a day per ticket (it used to repeat on every 10-min run)
                esc[iid] = now
                plan.append((iid, r["identifier"], "escalate", f"still stale after {len(h)} automatic wake-ups today"))
        elif allowed(iid, COOLDOWN_MIN * 60):
            plan.append((iid, r["identifier"], "wake", f"{r['agent']} idle on it {r['idle_min']:.0f} min, no run since the last note"))

    by_id = {r["id"]: r for r in rows}
    for iid, ident, kind, why in plan[:MAX_ACTIONS]:
        r = by_id[iid]
        if kind == "unblock":
            actions += [{"op": "status", "issueId": iid, "status": "todo"},
                        {"op": "comment", "issueId": iid, "body": f"[Auto-recovery] {r['agent']}, Paperclip marked this ticket blocked after losing track of a hand-off, but nothing is actually blocking it. It is back to todo and assigned to you. Please continue per the workflow."}]
        elif kind == "wake":
            actions.append({"op": "comment", "issueId": iid, "body": f"[Auto-recovery] {r['agent']}, this ticket has been waiting on you for about {r['idle_min']:.0f} minutes with no run since the last note (a hand-off wake was probably lost). Please pick it up per the workflow. If something is missing, say exactly what in one comment."})
        elif kind.startswith("handoff:"):
            target = kind.split(":", 1)[1]
            actions += [{"op": "comment", "issueId": iid, "body": f"[Auto-recovery] {r['agent']} wrote that this is ready for {target.split()[0]} but left the ticket assigned to itself, so nobody was woken. Handing it over to the {target} now. (A comment does not hand over a ticket: reassign it.)"},
                        {"op": "assign", "issueId": iid, "agentId": agent_ids[target], "status": "todo"}]
        elif kind == "owner_escalate":
            actions += [{"op": "comment", "issueId": iid, "body": f"ACTION NEEDED (Bhushan): this ticket belonged to {r['agent']} but nothing has happened on it for {r['idle_min'] / 1440:.0f} days and no run is active, so it is stuck. Decide: cancel it, or tell the agent what to do next. It is assigned to you so it does not sit unseen in the agents' queue."},
                        {"op": "assign_user", "issueId": iid, "userId": owner_user, "status": "todo"}]
            open(ALERTS, "a").write(f"{datetime.now(timezone.utc).isoformat()} {ident} stuck {r['idle_min'] / 1440:.0f} days with {r['agent']}: moved to Bhushan\n")
        elif kind == "escalate":
            # Paperclip parks a ticket after a cut-off run (execution_reconciliation_required) and then defers every wake-up forever.
            # A fresh continuation ticket is not under that guard, so open one for the same agent (once per ticket per day).
            try:
                parked = psql(f"select 1 from agent_wakeup_requests where payload->>'issueId'='{iid}' and reason='execution_reconciliation_required' and created_at > now() - interval '3 days' limit 1")
                cont_key = f"cont-{ident}-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
                if parked and r["status"] in ("todo", "in_progress", "in_review"):
                    actions.append({"op": "create_issue", "companyId": COMPANY, "projectId": r["project_id"], "assigneeAgentId": r["agent_id"], "priority": "high", "idempotencyKey": cont_key,
                                    "title": f"{(re.search(r'\[((?:CQP|TRAK|WOR)-\d+)\]', r['title'] or '') or [None, ident])[1] and '[' + (re.search(r'\[((?:CQP|TRAK|WOR)-\d+)\]', r['title'] or '') or [None, ident])[1] + ']'} Continue {ident} (parked by Paperclip after a cut-off run)",
                                    "description": f"Continuation of {ident}, which Paperclip parked (execution_reconciliation_required) so wake-ups no longer start. Open {ident} (https://paperclip.octriv.com/OCTPC/issues/{ident}), read its last comments and plan, check the branch/PR on GitHub for what is already done, and finish ONLY the remaining steps of the workflow (push, mark the PR ready if you are the last builder, read CI with gh run list/view, hand to QA). Do not redo finished work."})
                    log(f"{'CONTINUE':9} {ident}: parked by Paperclip -> continuation ticket for {r['agent']}")
            except Exception as e:
                log(f"WARN      continuation for {ident}: {str(e)[:100]}")
            try:
                sys.path.insert(0, "/opt/octriv-ops"); import notify
                _m = JIRA_KEY_RE.search(r["title"] or "")
                notify.notify(f"{(_m.group(1) + ' (' + ident + ')') if _m else ident} ({r['agent']}) is stuck: {len(history(iid))} automatic wake-ups did not start it. A continuation ticket was opened if Paperclip had parked it; otherwise please look. https://paperclip.octriv.com/OCTPC/issues/{ident}" + (f" | https://octriv.atlassian.net/browse/{_m.group(1)}" if _m else ""), "critical")
            except Exception:
                pass
            actions.append({"op": "comment", "issueId": iid, "body": f"ACTION NEEDED (Bhushan): automatic recovery woke {r['agent']} on this ticket {len(history(iid))} times today and it is still stalled. Please look at it (or ask Claude to). The sweeper will not touch it again today."})
            open(ALERTS, "a").write(f"{datetime.now(timezone.utc).isoformat()} {ident} still stale after repeated wake-ups ({r['agent']})\n")
        log(f"{kind.upper():9} {ident} ({r['agent']}, {r['status']}): {why}")
    if len(plan) > MAX_ACTIONS:
        log(f"NOTE      {len(plan) - MAX_ACTIONS} more candidate(s) deferred to the next run (per-run cap {MAX_ACTIONS})")

    # merged PRs -> close in_review tickets
    closed_projects = set()
    if CLOSE_MERGED:
        tok = github_token()
        reviews = [r for r in rows if r["status"] == "in_review"]
        # tickets parked with a person (to free WIP slots) are not in CANDIDATES, so they never closed when their PR merged
        reviews += psql(f"""select i.id, i.identifier, i.status, i.project_id, 'Bhushan' as agent from issues i
            where i.company_id='{COMPANY}' and i.assignee_user_id is not null and i.status='in_review' and i.hidden_at is null
            and i.origin_kind is distinct from 'routine_execution'""")
        for r in reviews:
            cm = psql(f"select body from issue_comments where issue_id='{r['id']}' order by created_at desc limit 40")
            cnt = {}
            for c in cm:
                for repo, num in re.findall(r"github\.com/bhushan-patil-official/([\w.-]+)/pull/(\d+)", c["body"]):
                    cnt[(repo, int(num))] = cnt.get((repo, int(num)), 0) + 1
            # the ticket's OWN PR is the one its comments mention most (sibling pieces are mentioned rarely)
            prs = {}
            for (repo, num), n in cnt.items():
                if repo not in prs or (n, num) > (cnt[(repo, prs[repo])], prs[repo]):
                    prs[repo] = num
            for repo, num in prs.items():
                pr = gh_pr(tok, repo, num) if tok else None
                if pr and pr.get("merged"):
                    plan_msg = f"{repo}#{num} merged {pr['merged_at'][:16]}Z"
                    log(f"{'CLOSE':9} {r['identifier']} ({r['agent']}): {plan_msg}")
                    actions += [{"op": "comment", "issueId": r["id"], "body": f"[Auto-recovery] PR #{num} (https://github.com/bhushan-patil-official/{repo}/pull/{num}) was merged on {pr['merged_at'][:16].replace('T', ' ')} UTC (verified on GitHub). Marking this ticket done; anything waiting on it is unblocked."},
                                {"op": "status", "issueId": r["id"], "status": "done"}]
                    closed_projects.add(r["project_id"])
                    break
        for pid in closed_projects:
            if pid in SYNC_ROUTINE:
                actions.append({"op": "run_routine", "routineId": SYNC_ROUTINE[pid]})

    try:
        provider_failover(state)
    except Exception as e:
        log(f"WARN      provider failover check skipped: {e}")
    try:
        human_handoffs(state)
    except Exception as e:
        log(f"WARN      human-handoff check skipped: {e}")
    try:
        pr_conflicts(state)
    except Exception as e:
        log(f"WARN      conflict check skipped: {e}")
    try:
        ci_billing_guard(state)
    except Exception as e:
        log(f"WARN      billing guard skipped: {e}")
    try:
        ci_fix_loop(state)
    except Exception as e:
        log(f"WARN      ci fix loop skipped: {e}")
    try:
        ci_report(state)
    except Exception as e:
        log(f"WARN      ci report skipped: {e}")
    try:
        repair_resume(state)
    except Exception as e:
        log(f"WARN      repair resume skipped: {e}")
    try:
        if APPLY and time.time() - state.get("_tok_report", 0) > 3600:
            subprocess.run(["/usr/bin/python3", "/opt/octriv-ops/token-report.py"], capture_output=True, timeout=180, check=True)
            state["_tok_report"] = time.time()
    except Exception as e:
        log(f"WARN      token report skipped: {e}")
    try:
        if APPLY and time.time() - state.get("_tick_metrics", 0) > 6 * 3600:
            subprocess.run(["/usr/bin/python3", "/opt/octriv-ops/ticket-metrics.py"], capture_output=True, timeout=300, check=True)
            state["_tick_metrics"] = time.time()
    except Exception as e:
        log(f"WARN      ticket metrics skipped: {e}")
    try:
        sync_jira_status(state)
    except Exception as e:
        log(f"WARN      jira status sync skipped: {e}")
    try:
        _env = _jira_env()
        if _env and not state.get("_billing", {}).get("active"):
            topup_intake(state, _env)
    except Exception as e:
        log(f"WARN      intake top-up skipped: {e}")
    try:
        if APPLY:
            sync_jira_attachments(state)
    except Exception as e:
        log(f"WARN      jira attachment sync skipped: {e}")
    try:
        if APPLY:
            prune_qa_screenshots(state)
    except Exception as e:
        log(f"WARN      qa screenshot prune skipped: {e}")
    if CLEAN:
        try:
            cleanup_orphan_worktrees()
        except Exception as e:
            log(f"WARN      orphan worktree cleanup skipped: {e}")
        try:
            cleanup_worktrees(state)
        except Exception as e:
            log(f"WARN      worktree cleanup skipped: {e}")
    # Jira follow-up: if any Jira-origin ticket in a project changed status since the last sync trigger,
    # run that project's Jira status-sync routine (the PM mirrors all statuses, rule 2b). Max once per 30 min per project; idle check every 6 h (was 10 min / 1 h: each run is an LLM run).
    snaps = state.get("_snap", {}); synct = state.get("_synct", {})
    for pid, rid in SYNC_ROUTINE.items():
        cur = {r["identifier"]: r["status"] for r in psql(f"select identifier, status from issues where project_id='{pid}' and title ~ '^\\[(CQP-|TRAK-|Jira WOR-)' and status <> 'cancelled' and updated_at > now() - interval '3 days'")}
        status_changed = cur != snaps.get(pid) and now - synct.get(pid, 0) > 1800
        # Jira-side changes (a person's comment, "changes requested", a status move) do not reach Paperclip by themselves,
        # so while a project has open Jira-linked work, run its sync at least hourly.
        has_open = any(v in ("todo", "in_progress", "in_review", "blocked") for v in cur.values())
        hourly = has_open and now - synct.get(pid, 0) > 6 * 3600
        if status_changed or hourly:
            changed = [k for k, v in cur.items() if (snaps.get(pid) or {}).get(k) != v]
            why = f"status change(s) {changed[:4]}{'…' if len(changed) > 4 else ''}" if status_changed else "hourly check for Jira-side comments and changes"
            log(f"{'JIRASYNC':9} project {pid[:8]}: {why} -> run Jira status-sync routine")
            if LLM_SYNC:
                actions.append({"op": "run_routine", "routineId": rid})
            if APPLY:
                snaps[pid] = cur; synct[pid] = now
    if APPLY:
        state["_snap"] = snaps; state["_synct"] = synct
    if not actions:
        log("OK        nothing stale")
        if APPLY:  # state must be saved even when nothing was done (it also holds the report / sync / prune timers)
            save_state({k: (v if k.startswith("_") else [t for t in v if now - t < 86400]) for k, v in state.items() if k.startswith("_") or any(now - t < 86400 for t in v)})
        return
    if not APPLY:
        log(f"DRYRUN    would perform {len(actions)} action(s); nothing changed")
        return
    res = act(actions)
    bad = [x for x in res if x.get("error") or (x.get("http") and x["http"] >= 300)]
    log(f"DONE      {len(res)} action(s), {len(bad)} failed" + (f": {bad}" if bad else ""))
    if any(x.get("http") == 401 for x in bad):
        alert("PAPERCLIP AUTH FAILED: board token rejected (401). Sweeper cannot write to Paperclip. Refresh it (see /opt/octriv-ops/token-watch.py).", "critical")
    elif bad:
        alert(f"SWEEPER: {len(bad)} of {len(res)} Paperclip action(s) failed, first: {bad[0]}")
    for iid, ident, kind, why in plan[:MAX_ACTIONS]:
        state.setdefault(iid, []).append(now)
    save_state({k: (v if k.startswith("_") else [t for t in v if now - t < 86400]) for k, v in state.items() if k.startswith("_") or any(now - t < 86400 for t in v)})


try:
    main()
except Exception as e:
    log(f"ERROR     {e}")
    sys.exit(1)
