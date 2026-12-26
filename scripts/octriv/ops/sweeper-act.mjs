// Runs INSIDE the paperclip-server container (as root). Reads actions from stdin and performs them with the
// board credential, which never leaves the container. Used only by /opt/octriv-ops/sweeper.py.
import fs from "node:fs";
const a = JSON.parse(fs.readFileSync("/opt/octriv/auth.json", "utf8"));
const cred = a.credentials["https://paperclip.octriv.com"];
const token = cred.token ?? cred.accessToken ?? cred.apiKey ?? cred.boardToken;
const h = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
const base = "https://paperclip.octriv.com/api";
const actions = JSON.parse(fs.readFileSync(0, "utf8"));
const out = [];
for (const act of actions) {
  try {
    let r;
    if (act.op === "comment") r = await fetch(`${base}/issues/${act.issueId}/comments`, { method: "POST", headers: h, body: JSON.stringify({ body: act.body }) });
    else if (act.op === "attach_file") {
      const buf = fs.readFileSync(act.path);
      const fd = new FormData();
      fd.append("file", new Blob([buf], { type: act.contentType || "application/octet-stream" }), act.filename);
      r = await fetch(`${base}/companies/${act.companyId}/issues/${act.issueId}/attachments`, { method: "POST", headers: { Authorization: h.Authorization }, body: fd });
    }
    else if (act.op === "cancel_run") r = await fetch(`${base}/heartbeat-runs/${act.runId}/cancel`, { method: "POST", headers: h, body: "{}" });
    else if (act.op === "get") { const g = await fetch(`${base}${act.path}`, { headers: h }); out.push({ op: "get", http: g.status, body: (await g.text()).slice(0, 1800) }); continue; }
    else if (act.op === "agent_timeout") r = await fetch(`${base}/agents/${act.agentId}`, { method: "PATCH", headers: h, body: JSON.stringify({ adapterConfig: { timeoutSec: act.timeoutSec } }) });
    else if (act.op === "status") r = await fetch(`${base}/issues/${act.issueId}`, { method: "PATCH", headers: h, body: JSON.stringify({ status: act.status }) });
    else if (act.op === "assign") r = await fetch(`${base}/issues/${act.issueId}`, { method: "PATCH", headers: h, body: JSON.stringify({ assigneeAgentId: act.agentId, assigneeUserId: null, status: act.status ?? "todo" }) });
    else if (act.op === "agent_model") r = await fetch(`${base}/agents/${act.agentId}`, { method: "PATCH", headers: h, body: JSON.stringify({ adapterConfig: { model: act.model } }) });
    else if (act.op === "create_issue") r = await fetch(`${base}/companies/${act.companyId}/issues`, { method: "POST", headers: h, body: JSON.stringify({ title: act.title, description: act.description, ...(act.assigneeAgentId ? { assigneeAgentId: act.assigneeAgentId } : { assigneeUserId: act.assigneeUserId }), ...(act.projectId ? { projectId: act.projectId } : {}), status: act.status ?? "todo", priority: act.priority ?? "high", idempotencyKey: act.idempotencyKey }) });
    else if (act.op === "assign_user") r = await fetch(`${base}/issues/${act.issueId}`, { method: "PATCH", headers: h, body: JSON.stringify({ assigneeUserId: act.userId, assigneeAgentId: null, status: act.status ?? "in_review" }) });
    else if (act.op === "run_routine") r = await fetch(`${base}/routines/${act.routineId}/run`, { method: "POST", headers: h, body: "{}" });
    else if (act.op === "ws_readiness") {
      const g = await fetch(`${base}/execution-workspaces/${act.workspaceId}/close-readiness`, { headers: h });
      const j = await g.json().catch(() => ({}));
      out.push({ op: act.op, ref: act.workspaceId, http: g.status, state: j.state, blocking: (j.blockingReasons ?? []).map((x) => String(x).slice(0, 90)), warnings: (j.warnings ?? []).map((x) => String(x).slice(0, 120)), git: j.git ? { ahead: j.git.aheadCount ?? null, dirty: j.git.dirtyEntryCount ?? null } : null });
      continue;
    }
    else if (act.op === "ws_archive") {
      r = await fetch(`${base}/execution-workspaces/${act.workspaceId}`, { method: "PATCH", headers: h, body: JSON.stringify({ status: "archived", cleanupReason: act.reason }) });
    }
    else { out.push({ op: act.op, error: "unknown op" }); continue; }
    out.push({ op: act.op, ref: act.issueId ?? act.routineId, http: r.status });
  } catch (e) { out.push({ op: act.op, error: String(e) }); }
}
console.log(JSON.stringify(out));
