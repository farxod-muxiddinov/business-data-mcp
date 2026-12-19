// Renders demo/session.json, recorded from the real server over stdio by demo/record_session.py.
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const MAX_ROWS = 8;
let D;

function cell(v) {
  if (v === null || v === undefined) return `<td class="null">null</td>`;
  if (Array.isArray(v)) return `<td class="mono">${esc(v.join(", "))}</td>`;
  if (typeof v === "object") return `<td class="mono">${esc(JSON.stringify(v))}</td>`;
  return `<td>${esc(v)}</td>`;
}
function table(cols, rows) {
  const shown = rows.slice(0, MAX_ROWS);
  const more = rows.length > MAX_ROWS ? `<p class="tiny muted">+ ${rows.length - MAX_ROWS} more rows</p>` : "";
  return `<div class="table-wrap"><table><thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>${shown
    .map((r) => `<tr>${r.map(cell).join("")}</tr>`).join("")}</tbody></table></div>${more}`;
}
const objTable = (list) => {
  const cols = [...new Set(list.flatMap((o) => Object.keys(o)))];
  return table(cols, list.map((o) => cols.map((c) => o[c])));
};

function renderData(d) {
  if (Array.isArray(d.columns) && Array.isArray(d.rows)) {
    const note = d.pii_hidden ? `<p class="tiny muted">pii_hidden: true · ${d.row_count} rows · ${d.ms} ms</p>` : "";
    return table(d.columns, d.rows) + note;
  }
  const scalars = [], blocks = [];
  for (const [k, v] of Object.entries(d)) {
    if (k === "row_count") continue;
    if (Array.isArray(v) && v.length && typeof v[0] === "object") blocks.push(`<p class="tiny muted"><b>${esc(k)}</b></p>${objTable(v)}`);
    else if (Array.isArray(v) && !v.length) scalars.push([k, "[]"]);
    else scalars.push([k, typeof v === "object" ? JSON.stringify(v) : v]);
  }
  const kv = scalars.length ? `<dl class="kv">${scalars.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>` : "";
  return kv + blocks.join("");
}
function renderResult(r) {
  return r.is_error ? `<div class="err">${esc(r.text.replace(/^Error executing tool \w+: /, ""))}</div>` : renderData(r.data);
}

function renderSession(name) {
  document.querySelectorAll("[data-session]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.session === name)));
  const role = name === "support" ? "support" : "analyst";
  $("#session").innerHTML = D[name].map((s) => `
    <div class="turn">
      <div class="say"><div class="av" aria-hidden="true">AI</div><div class="bubble">${esc(s.say)}</div></div>
      <div class="call">
        <div class="call-head"><span class="name">${esc(s.tool)}</span>
          <span class="args">${esc(JSON.stringify(s.args))}</span>
          <span class="pill ${s.result.is_error ? "bad" : "ok"}">${s.result.is_error ? "refused" : "ok"}</span>
          <span class="tiny muted">role: ${role}</span></div>
        <div class="call-body">${renderResult(s.result)}</div>
      </div>
    </div>`).join("");
}

function renderAttacks() {
  const blocked = D.attacks.filter((a) => a.result.is_error).length;
  $("#blocked-count").textContent = `${blocked} / ${D.attacks.length} blocked`;
  $("#attacks").innerHTML = `<thead><tr><th>Attempt</th><th>SQL sent by the agent</th><th>Server answer</th></tr></thead><tbody>` +
    D.attacks.map((a) => `<tr><td>${esc(a.say)}</td><td class="mono">${esc(a.args.sql)}</td>
      <td>${a.result.is_error ? `<span class="pill bad">blocked</span> ${esc(a.result.text.replace(/^Error executing tool \w+: /, ""))}` : `<span class="pill ok">ran</span>`}</td></tr>`).join("") + "</tbody>";
}

const ROLE_NOTE = {
  analyst: "Analytics only: read-only tools and ad-hoc SQL. Customer email and phone read as null.",
  support: "Customer service: look up orders and customers (contacts masked), update tickets, request refunds. No free-form SQL.",
  manager: "Everything, full contact details, and the approval queue. Approving still happens outside the agent, in the CLI.",
};
function renderTools(role) {
  document.querySelectorAll("[data-role]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.role === role)));
  $("#role-note").textContent = `${D.roles[role].length} tools. ${ROLE_NOTE[role]}`;
  $("#tool-grid").innerHTML = D.roles[role].map((t) => {
    const props = Object.entries(t.input_schema.properties || {}).map(([k, v]) => {
      const type = v.enum ? v.enum.join(" | ") : v.anyOf ? v.anyOf.map((x) => (x.enum ? x.enum.join(" | ") : x.type)).join(" | ") : v.type;
      return `${k}: ${type}${(t.input_schema.required || []).includes(k) ? "" : "?"}`;
    });
    return `<div class="tool"><div class="card-head"><span class="name">${esc(t.name)}</span>
      <span class="pill ${t.read_only ? "read" : "write"}">${t.read_only ? "read-only" : "writes"}</span></div>
      <p>${esc(t.description.split("\n\n")[0].replace(/\s*\n\s*/g, " "))}</p>
      <div class="params">${props.length ? esc(props.join(", ")) : "no arguments"}</div></div>`;
  }).join("");
}

function renderAudit() {
  const req = D.approval[0].result.data.requests[0];
  $("#approval").innerHTML = `
    <div class="step"><b>1 · Agent asks</b><span class="muted tiny">support agent → request_refund</span>
      <p>$${req.amount} on order ${req.order_id}<br><span class="tiny muted">${esc(req.reason)}</span></p><span class="pill write">pending_approval</span></div>
    <div class="step"><b>2 · Human decides</b><span class="muted tiny">not an MCP tool, so no agent can call it</span>
      <pre class="code">${esc(D.approval_cli)}</pre></div>
    <div class="step"><b>3 · Recorded</b><span class="muted tiny">by ${esc(D.approval_decision.by)}</span>
      <p>Request #${D.approval_decision.request_id}</p><span class="pill ok">${esc(D.approval_decision.status)}</span></div>`;
  $("#audit").innerHTML = `<thead><tr><th>Time (UTC)</th><th>Role</th><th>Tool</th><th>Arguments</th><th>Outcome</th></tr></thead><tbody>` +
    D.audit.map((e) => `<tr><td class="mono">${esc(e.ts.slice(11, 19))}</td><td>${esc(e.role)}</td><td class="mono">${esc(e.tool)}</td>
      <td class="mono">${esc(JSON.stringify(e.args).slice(0, 140))}</td>
      <td><span class="pill ${e.outcome === "ok" ? "ok" : "bad"}">${esc(e.outcome)}</span></td></tr>`).join("") + "</tbody>";
}

function renderOverview() {
  const blocked = D.attacks.filter((a) => a.result.is_error).length;
  $("#tiles").innerHTML = [
    [D.roles.manager.length, "tools, scoped by 3 roles"],
    [`${blocked}/${D.attacks.length}`, "SQL attacks blocked"],
    ["24", "automated tests"],
    ["0", "refunds paid without a human"],
  ].map(([v, l]) => `<div class="tile"><div class="value">${esc(v)}</div><div class="label">${esc(l)}</div></div>`).join("");
  $("#desktop-config").textContent = JSON.stringify({
    mcpServers: { "business-data": {
      command: "C:/path/to/business-data-mcp/.venv/Scripts/python.exe",
      args: ["-m", "bizmcp", "serve", "--role", "support",
        "--db", "C:/path/to/business-data-mcp/data/store.db", "--audit", "C:/path/to/business-data-mcp/logs/audit.jsonl"],
    } },
  }, null, 2);
}

function showTab(name) {
  if (!document.getElementById(`tab-${name}`)) name = "overview";
  document.querySelectorAll(".tabs button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === name)));
  document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
}
document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => {
  showTab(b.dataset.tab);
  history.replaceState(null, "", b.dataset.tab === "overview" ? location.pathname : `#${b.dataset.tab}`);
}));
document.querySelectorAll("[data-session]").forEach((b) => b.addEventListener("click", () => renderSession(b.dataset.session)));
document.querySelectorAll("[data-role]").forEach((b) => b.addEventListener("click", () => renderTools(b.dataset.role)));
showTab(location.hash.slice(1) || "overview");

fetch("demo/session.json").then((r) => r.json()).then((d) => {
  D = d;
  renderOverview(); renderSession("support"); renderAttacks(); renderTools("support"); renderAudit();
});
