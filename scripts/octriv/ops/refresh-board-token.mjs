import fs from "fs";
const F = "/opt/octriv/auth.json";
const store = JSON.parse(fs.readFileSync(F, "utf8"));
const apiBase = Object.keys(store.credentials)[0];
const j = async (u, o = {}) => { const r = await fetch(u, { ...o, headers: { "content-type": "application/json", ...(o.headers || {}) } }); if (!r.ok) throw new Error(u + " " + r.status); return r.json(); };
const ch = await j(`${apiBase}/api/cli-auth/challenges`, { method: "POST", body: JSON.stringify({ command: "sweeper token refresh", clientName: "paperclipai cli (board)", requestedAccess: "board", requestedCompanyId: null }) });
console.log("APPROVE_URL " + (ch.approvalUrl || apiBase + ch.approvalPath) + " expires " + ch.expiresAt);
const end = Date.parse(ch.expiresAt);
while (Date.now() < end) {
  const s = await j(`${apiBase}/api${ch.pollPath}?token=${encodeURIComponent(ch.token)}`);
  if (s.status === "approved") {
    const me = await j(`${apiBase}/api/cli-auth/me`, { headers: { authorization: `Bearer ${ch.boardApiToken}` } });
    const now = new Date().toISOString();
    store.credentials[apiBase] = { ...store.credentials[apiBase], token: ch.boardApiToken, updatedAt: now, userId: me.userId ?? store.credentials[apiBase].userId };
    fs.writeFileSync("/tmp/auth.new.json", JSON.stringify(store, null, 2) + "\n", { mode: 0o600 });
    console.log("DONE new auth file written to /tmp/auth.new.json");
    process.exit(0);
  }
  if (s.status !== "pending") { console.log("ENDED " + s.status); process.exit(1); }
  await new Promise(r => setTimeout(r, 2000));
}
console.log("ENDED timeout"); process.exit(1);
