// Pure functions are exported for `node --test`; init() wires the DOM.
export const COLUMNS = ["proposed", "new", "planning", "planned", "approved",
  "implementing", "in_review", "mergeable", "done"];
const TERMINAL = ["rejected", "done", "cancelled", "failed"];

const WEEK = 7 * 24 * 3600 * 1000;

// Every task is visible; finished ones (done, cancelled, rejected, failed) sit in "done" for a week.
export function columns(state, now = Date.now()) {
  const column = t => TERMINAL.includes(t.state) ? "done" : t.state === "approving" ? "approved" : t.state;
  const recent = t => !TERMINAL.includes(t.state) || !t.updated_at || now - Date.parse(t.updated_at) < WEEK;
  return COLUMNS.map(s => ({ state: s, tasks: state.tasks.filter(t => column(t) === s && recent(t)) }));
}

export function actionsFor(task) {
  if (task.state === "approving") return task.error ? ["approve"] : [];   // approve again resumes a failed approval
  return { proposed: ["accept", "reject"], planned: ["approve", "replan"] }[task.state] || [];
}

export function detailActions(task) {
  if (TERMINAL.includes(task.state)) return [];
  return [
    ...actionsFor(task),
    ...((task.attention || "").startsWith("blocker ") ? ["unblock"] : []),
    ...(task.attention || task.error ? ["retry"] : []),
    task.paused ? "resume" : "pause",
    "cancel",
  ];
}

function retryTime(iso) {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}

export function badges(state, task, now = Date.now()) {
  const run = (state.runs || []).find(r => r.task_id === task.id && r.result === "running");
  return [
    ...(TERMINAL.includes(task.state) && task.state !== "done"
      ? [{ kind: "final", text: task.state[0].toUpperCase() + task.state.slice(1) }] : []),
    ...(run ? [{ kind: "run", text: run.role }] : []),
    ...((state.runs || []).some(r => r.task_id === task.id && r.result === "rate_limited") ? [{ kind: "limited", text: "rate limited" }] : []),
    ...(task.blocked ? [{ kind: "blocked", text: "blocked" }] : []),
    ...(task.paused ? [{ kind: "paused", text: "paused" }] : []),
    ...(task.attention ? [{ kind: "attention", text: task.attention }] : []),
    ...(!task.attention && Date.parse(task.retry_at) > now   // gone once the retry time has passed or the text is not a date
      ? [{ kind: "limited", text: `retrying ${task.attempts}/${state.retries ?? 3} at ${retryTime(task.retry_at)}: ${task.cause}` }] : []),
  ];
}

export function runStatus(run, task, state, now = Date.now()) {
  if (run.result === "rate_limited") {
    return state.rate_limited_until && Date.parse(state.rate_limited_until) > now
      ? `rate limited until ${state.rate_limited_until}` : "rate limited, resumes when usage drops";
  }
  return (task.attention || "").startsWith("waiting for you") ? "waiting for you" : "working";
}

export function limitsText(state) {
  const text = Object.entries(state.limits || {}).map(([k, [used, max]]) => `${k} ${used}/${max}`).join(" · ");
  return state.throttled ? `${text} · no new sessions: ${state.throttled}` : text;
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
export const safeUrl = url => (/^https?:\/\//i.test(url || "") ? url : "");

export const prLabel = pr => `${pr.repo}${(pr.url || "").includes("/merge_requests/") ? "!" : "#"}${pr.number}`;

export function linkChips(state, task) {
  const chips = task.ext_ref ? [{ kind: "ticket", text: task.ext_ref, url: safeUrl(task.ext_url), title: task.ext_ref }] : [];
  return chips.concat(prsFor(state, task.id).filter(p => p.number).map(p =>
    ({ kind: "pr", text: prLabel(p), url: safeUrl(p.url), title: `${p.repo} PR ${p.number} · ${p.state}` })));
}

export function rebasesText(pr) {
  const n = pr.rebases || 0, a = pr.rebase_agents || 0;
  if (!n && !a) return "–";
  return a > 0 ? `${n} (${a} agent)` : String(n);
}

export function repoOptions(repos, selected = "") {
  return ['<option value="">auto discover</option>', ...repos.map(r =>
    `<option value="${esc(r)}"${r === selected ? " selected" : ""}>${esc(r)}</option>`)].join("");
}
const pending = new Set();  // task ids with an action in flight
const button = (action, id) => `<button data-action="${action}" data-id="${id}"${pending.has(String(id)) ? " disabled" : ""}>${action}</button>`;
let current = null;   // last /api/state
let openTask = null;  // id shown in the detail panel

const prio = p => `<span class="prio ${esc(p).toLowerCase()}" title="Priority ${esc(p)}"><i><b></b><b></b><b></b></i>${esc(p)}</span>`;
const chip = b => `<span class="chip ${b.kind}" title="${esc(b.text)}">${esc(b.text)}</span>`;

const linkChip = c => c.url
  ? `<a class="chip link ${c.kind}" href="${esc(c.url)}" target="_blank" rel="noopener" title="${esc(c.title)}">${esc(c.text)}</a>`
  : `<span class="chip ${c.kind}" title="${esc(c.title)}">${esc(c.text)}</span>`;

function renderBoard(state) {
  const board = document.getElementById("board");
  const scroll = Object.fromEntries([...board.querySelectorAll("[data-column]")].map(c => [c.dataset.column, c.querySelector(".cards").scrollTop]));
  board.innerHTML = columns(state).map(c => `
    <section class="column" data-column="${c.state}">
      <h2>${c.state.replace("_", " ")} <span>${c.tasks.length}</span></h2>
      <div class="cards">${c.tasks.map(t => `<article class="card${TERMINAL.includes(t.state) ? " finished" : ""}" data-open="${t.id}" tabindex="0">
        <div class="top"><span class="key">TQ-${t.id}${t.kind === "epic" ? " · epic" : ""}</span>${prio(t.priority)}</div>
        <div class="title">${esc(t.title)}</div>
        <div class="chips">${t.repo ? chip({ kind: "repo", text: t.repo }) : ""}${linkChips(state, t).map(linkChip).join("")}${badges(state, t).map(chip).join("")}</div>
        ${actionsFor(t).length ? `<div class="card-actions">${actionsFor(t).map(a => button(a, t.id)).join("")}</div>` : ""}
        </article>`).join("")}</div>
    </section>`).join("");
  board.querySelectorAll("[data-column]").forEach(c => { c.querySelector(".cards").scrollTop = scroll[c.dataset.column] || 0; });
}

function renderAgents(state) {
  const title = id => esc((state.tasks.find(t => t.id === id) || {}).title);
  document.getElementById("agents").innerHTML = state.runs.length ? `<table>
    <tr><th>Task</th><th>Role</th><th>Model</th><th>Runtime</th><th>Status</th><th>Attach</th></tr>
    ${state.runs.map(r => {
      const task = state.tasks.find(t => t.id === r.task_id) || {};
      return `<tr><td>#${r.task_id} ${title(r.task_id)}</td><td>${esc(r.role)}</td><td>${esc(r.model)}</td>
        <td>${runtime(r)}</td><td>${esc(runStatus(r, task, state))}</td>
        <td><code class="copy" title="click to copy">${esc(attachCommand(r))}</code></td></tr>`;
    }).join("")}</table>` : `<p class="empty">No agents running</p>`;
}

function renderPrs(state) {
  const open = state.prs.filter(p => ["draft", "ready", "mergeable"].includes(p.state));
  document.getElementById("prs").innerHTML = open.length ? `<table>
    <tr><th>Task</th><th>PR</th><th>State</th><th>CI</th><th>Review</th><th>Rebases</th></tr>
    ${open.map(p => `<tr><td>#${p.task_id}</td><td><a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(prLabel(p))}</a></td>
      <td>${esc(p.state)}</td><td>${esc(p.ci || "–")}</td><td>${esc(p.review || "–")}</td>
      <td>${esc(rebasesText(p))}</td></tr>`).join("")}</table>`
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
    <span class="key">TQ-${t.id}</span>
    <h2>${esc(t.title)}</h2>
    <div class="meta"><span>${esc(t.state.replace("_", " "))}</span><span>${safeUrl(t.ext_url) ? `<a href="${esc(t.ext_url)}" target="_blank" rel="noopener">${esc(t.ext_ref)}</a>` : esc(t.ext_ref || "idea")}</span><span>source ${esc(t.source)}</span></div>
    ${t.attention ? `<p class="alert attention">${esc(t.attention)}</p>` : ""}
    ${t.error ? `<p class="alert blocked">${esc(t.error)}</p>` : ""}
    <div class="actions">
      <select name="priority" data-id="${t.id}">${["P0", "P1", "P2", "P3"].map(p =>
        `<option${p === t.priority ? " selected" : ""}>${p}</option>`).join("")}</select>
      ${detailActions(t).map(a => button(a, t.id)).join("")}
    </div>
    <h3>Plan</h3><pre>${esc(t.plan_md || t.body)}</pre>
    <h3>Blocked by</h3>${list(t.deps, d => `#${d.blocked_by_id}`)}
    <h3>PRs</h3>${list(t.prs, p => `${p.url ? `<a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(prLabel(p))}</a>` : esc(p.repo)} · ${esc(p.state)}${rebasesText(p) === "–" ? "" : ` · rebases ${esc(rebasesText(p))}`}`)}
    <h3>Runs</h3>${list(t.runs, r => `${esc(r.role)} · ${esc(r.model || "")} · ${esc(r.result)} · ${esc(r.started_at)}`)}
    <h3>Notes</h3>${list(t.notes, n => esc(n.text))}`;
}

function showView() {
  const view = (location.hash || "#board").slice(1);
  for (const id of ["board", "agents", "prs"]) document.getElementById(id).hidden = id !== view;
  document.querySelectorAll("nav a").forEach(a => a.classList.toggle("active", a.hash === `#${view}`));
}

const post = (url, body) => fetch(url, { method: "POST", headers: { "Content-Type": "application/json",
  "X-TQ-Token": document.querySelector('meta[name="tq-token"]').content },
  body: JSON.stringify(body || {}) });

async function act(id, action, body = {}) {
  if (action === "replan") {
    body.reason = prompt("What should change in the plan?");
    if (body.reason === null) return;
  }
  if (action === "cancel" && !confirm(`Cancel task #${id}? Running agents are stopped.`)) return;
  id = String(id);
  pending.add(id);
  const buttons = document.querySelectorAll(`button[data-action][data-id="${id}"]`);
  buttons.forEach(b => { b.disabled = true; });
  let failed = true;
  try {
    const res = await post(`/api/tasks/${id}/${action}`, body);
    failed = !res.ok;
    if (failed) alert((await res.json()).error);
  } catch (e) {
    alert(e.message);
  } finally {
    pending.delete(id);
    if (failed) buttons.forEach(b => { b.disabled = false; });
  }
}

export async function init() {
  const tick = async () => {
    try {
      current = await (await fetch("/api/state")).json();
    } catch { return; /* daemon restarting */ }
    const sel = document.querySelector("#add select[name=repo]"), repos = JSON.stringify(current.repos || []);
    if (sel.dataset.repos !== repos) { sel.innerHTML = repoOptions(current.repos || [], sel.value); sel.dataset.repos = repos; }
    renderBoard(current); renderAgents(current); renderPrs(current);
    document.getElementById("limits").textContent = limitsText(current) +
      (current.usage ? ` · usage ${current.usage.session_pct}% / ${current.usage.weekly_pct}% week` : "");
    const pause = document.getElementById("pause");
    pause.textContent = current.paused ? "resume all" : "pause all";
    await renderDetail();
  };
  document.getElementById("add").addEventListener("submit", async e => {
    e.preventDefault();
    const { input, repo, priority } = e.target.elements;
    const res = await post("/api/tasks", { input: input.value, repo: repo.value, priority: priority.value });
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
    if (e.target.closest("a[href]")) return;
    const card = e.target.closest("[data-open]");
    if (card) { openTask = card.dataset.open; await renderDetail(); }
  });
  document.body.addEventListener("change", async e => {
    if (e.target.name === "priority" && e.target.dataset.id) { await act(e.target.dataset.id, "priority", { priority: e.target.value }); await tick(); }
  });
  document.body.addEventListener("keydown", async e => {
    const card = e.key === "Enter" && e.target.closest("[data-open]");
    if (card && !e.target.closest("button") && !e.target.closest("a")) { openTask = card.dataset.open; await renderDetail(); }
    if (e.key === "Escape" && openTask) { openTask = null; await renderDetail(); }
  });
  window.addEventListener("hashchange", showView);
  showView();
  await tick();
  setInterval(tick, 3000);
}
