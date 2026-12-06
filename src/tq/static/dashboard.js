// Pure functions are exported for `node --test`; init() wires the DOM.
export const COLUMNS = ["proposed", "new", "planning", "planned", "approved",
  "implementing", "in_review", "mergeable", "done"];
const TERMINAL = ["rejected", "done", "cancelled", "failed"];

const WEEK = 7 * 24 * 3600 * 1000;

// Every task is visible; finished ones (done, cancelled, rejected, failed) sit in "done" for a week.
export function columns(state, now = Date.now()) {
  const column = t => TERMINAL.includes(t.state) ? "done" : t.state;
  const recent = t => !TERMINAL.includes(t.state) || !t.updated_at || now - Date.parse(t.updated_at) < WEEK;
  return COLUMNS.map(s => ({ state: s, tasks: state.tasks.filter(t => column(t) === s && recent(t)) }));
}

export function actionsFor(task) {
  return { proposed: ["accept", "reject"], planned: ["approve", "replan"] }[task.state] || [];
}

export function detailActions(task) {
  if (TERMINAL.includes(task.state)) return [];
  return [
    ...actionsFor(task),
    ...(task.attention || task.error ? ["retry"] : []),
    task.paused ? "resume" : "pause",
    "cancel",
  ];
}

export function badges(state, task) {
  const run = (state.runs || []).find(r => r.task_id === task.id && r.result === "running");
  return [
    ...(TERMINAL.includes(task.state) && task.state !== "done"
      ? [{ kind: "final", text: task.state[0].toUpperCase() + task.state.slice(1) }] : []),
    ...(run ? [{ kind: "run", text: run.role }] : []),
    ...(task.blocked ? [{ kind: "blocked", text: "blocked" }] : []),
    ...(task.paused ? [{ kind: "paused", text: "paused" }] : []),
    ...(task.attention ? [{ kind: "attention", text: task.attention }] : []),
  ];
}

export function limitsText(state) {
  return Object.entries(state.limits || {}).map(([k, [used, max]]) => `${k} ${used}/${max}`).join(" · ");
}

export function attachCommand(run) {
  return run.session_id ? `claude attach ${run.session_id}` : "";
}

export function runtime(run, now = Date.now()) {
  const min = Math.max(0, Math.round((now - Date.parse(run.started_at)) / 60000));
  return min < 60 ? `${min}m` : `${Math.floor(min / 60)}h ${min % 60}m`;
}

export function prsFor(state, taskId) {
  return (state.prs || []).filter(p => p.task_id === taskId);
}

const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const BADGE_ICON = { run: "● ", blocked: "⛔ ", paused: "⏸ ", final: "✕ " };
const button = (action, id) => `<button data-action="${action}" data-id="${id}">${action}</button>`;
let current = null;   // last /api/state
let openTask = null;  // id shown in the detail panel

function renderBoard(state) {
  document.getElementById("board").innerHTML = columns(state).map(c => `
    <section class="column" data-column="${c.state}">
      <h2>${c.state.replace("_", " ")} <span>${c.tasks.length}</span></h2>
      ${c.tasks.map(t => `<article class="card" data-open="${t.id}">
        <div class="meta">#${t.id} · ${t.priority}${t.repo ? " · " + esc(t.repo) : ""}${t.kind === "epic" ? " · epic" : ""}</div>
        <div class="title">${esc(t.title)}</div>
        ${badges(state, t).map(b => `<div class="badge ${b.kind}">${BADGE_ICON[b.kind] || "⚠ "}${esc(b.text)}</div>`).join("")}
        ${actionsFor(t).map(a => button(a, t.id)).join("")}
        </article>`).join("")}
    </section>`).join("");
}

function renderAgents(state) {
  const title = id => esc((state.tasks.find(t => t.id === id) || {}).title);
  document.getElementById("agents").innerHTML = state.runs.length ? `<table>
    <tr><th>Task</th><th>Role</th><th>Model</th><th>Runtime</th><th>Status</th><th>Attach</th></tr>
    ${state.runs.map(r => {
      const task = state.tasks.find(t => t.id === r.task_id) || {};
      const waiting = (task.attention || "").startsWith("waiting for you");
      return `<tr><td>#${r.task_id} ${title(r.task_id)}</td><td>${esc(r.role)}</td><td>${esc(r.model)}</td>
        <td>${runtime(r)}</td><td>${waiting ? "waiting for you" : "working"}</td>
        <td><code class="copy" title="click to copy">${esc(attachCommand(r))}</code></td></tr>`;
    }).join("")}</table>` : `<p class="empty">No agents running</p>`;
}

function renderPrs(state) {
  const open = state.prs.filter(p => ["draft", "ready", "mergeable"].includes(p.state));
  document.getElementById("prs").innerHTML = open.length ? `<table>
    <tr><th>Task</th><th>PR</th><th>State</th><th>CI</th><th>Review</th></tr>
    ${open.map(p => `<tr><td>#${p.task_id}</td><td><a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.repo)}#${p.number}</a></td>
      <td>${esc(p.state)}</td><td>${esc(p.ci || "–")}</td><td>${esc(p.review || "–")}</td></tr>`).join("")}</table>`
    : `<p class="empty">No open PRs</p>`;
}

async function renderDetail() {
  const el = document.getElementById("detail");
  if (!openTask) { el.hidden = true; return; }
  const res = await fetch(`/api/tasks/${openTask}`);
  if (!res.ok) { el.hidden = true; return; }
  const t = await res.json();
  el.hidden = false;
  const list = (items, fmt) => items.length ? `<ul>${items.map(i => `<li>${fmt(i)}</li>`).join("")}</ul>` : "<p class=\"empty\">none</p>";
  el.innerHTML = `
    <button class="close" data-close>×</button>
    <h2>#${t.id} ${esc(t.title)}</h2>
    <div class="meta">${esc(t.state)} · ${esc(t.ext_ref || "idea")} · source ${esc(t.source)}</div>
    ${t.attention ? `<p class="badge attention">⚠ ${esc(t.attention)}</p>` : ""}
    ${t.error ? `<p class="badge blocked">${esc(t.error)}</p>` : ""}
    <div class="actions">
      <select name="priority" data-id="${t.id}">${["P0", "P1", "P2", "P3"].map(p =>
        `<option${p === t.priority ? " selected" : ""}>${p}</option>`).join("")}</select>
      ${detailActions(t).map(a => button(a, t.id)).join("")}
    </div>
    <h3>Plan</h3><pre>${esc(t.plan_md || t.body)}</pre>
    <h3>Blocked by</h3>${list(t.deps, d => `#${d.blocked_by_id}`)}
    <h3>PRs</h3>${list(t.prs, p => `${esc(p.repo)} ${p.url ? `<a href="${esc(p.url)}" target="_blank" rel="noopener">#${p.number}</a>` : ""} · ${esc(p.state)}`)}
    <h3>Runs</h3>${list(t.runs, r => `${esc(r.role)} · ${esc(r.model || "")} · ${esc(r.result)} · ${esc(r.started_at)}`)}
    <h3>Notes</h3>${list(t.notes, n => esc(n.text))}`;
}

function showView() {
  const view = (location.hash || "#board").slice(1);
  for (const id of ["board", "agents", "prs"]) document.getElementById(id).hidden = id !== view;
  document.querySelectorAll("nav a").forEach(a => a.classList.toggle("active", a.hash === `#${view}`));
}

const post = (url, body) => fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body || {}) });

async function act(id, action, body = {}) {
  if (action === "replan") {
    body.reason = prompt("What should change in the plan?");
    if (body.reason === null) return;
  }
  if (action === "cancel" && !confirm(`Cancel task #${id}? Running agents are stopped.`)) return;
  const res = await post(`/api/tasks/${id}/${action}`, body);
  if (!res.ok) alert((await res.json()).error);
}

export async function init() {
  const tick = async () => {
    try {
      current = await (await fetch("/api/state")).json();
    } catch { return; /* daemon restarting */ }
    renderBoard(current); renderAgents(current); renderPrs(current);
    document.getElementById("limits").textContent = limitsText(current) +
      (current.usage ? ` · usage ${current.usage.session_pct}% / ${current.usage.weekly_pct}% week` : "");
    const pause = document.getElementById("pause");
    pause.textContent = current.paused ? "resume all" : "pause all";
    await renderDetail();
  };
  document.getElementById("add").addEventListener("submit", async e => {
    e.preventDefault();
    const input = e.target.elements.input;
    const res = await post("/api/tasks", { input: input.value });
    if (res.ok) input.value = "";
    else alert((await res.json()).error);
    await tick();
  });
  document.getElementById("pause").addEventListener("click", async () => {
    await post(current && current.paused ? "/api/resume" : "/api/pause");
    await tick();
  });
  document.body.addEventListener("click", async e => {
    const b = e.target.closest("button[data-action]");
    if (b) { await act(b.dataset.id, b.dataset.action); return tick(); }
    if (e.target.closest("[data-close]")) { openTask = null; return renderDetail(); }
    const copy = e.target.closest("code.copy");
    if (copy) { navigator.clipboard?.writeText(copy.textContent); return; }
    const card = e.target.closest("[data-open]");
    if (card) { openTask = card.dataset.open; await renderDetail(); }
  });
  document.body.addEventListener("change", async e => {
    if (e.target.name === "priority") { await act(e.target.dataset.id, "priority", { priority: e.target.value }); await tick(); }
  });
  window.addEventListener("hashchange", showView);
  showView();
  await tick();
  setInterval(tick, 3000);
}
