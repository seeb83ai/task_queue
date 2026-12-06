// Pure functions are exported for `node --test`; init() wires the DOM.
export const COLUMNS = ["proposed", "new", "planning", "planned", "approved",
  "implementing", "in_review", "mergeable", "done"];

export function columns(state) {
  return COLUMNS.map(s => ({ state: s, tasks: state.tasks.filter(t => t.state === s) }));
}

export function actionsFor(task) {
  return { proposed: ["accept", "reject"], planned: ["approve", "replan"] }[task.state] || [];
}

export function badges(state, task) {
  const run = (state.runs || []).find(r => r.task_id === task.id && r.result === "running");
  return [
    ...(run ? [{ kind: "run", text: run.role }] : []),
    ...(task.blocked ? [{ kind: "blocked", text: "blocked" }] : []),
    ...(task.attention ? [{ kind: "attention", text: task.attention }] : []),
  ];
}

const esc = s => String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

function render(state) {
  document.getElementById("board").innerHTML = columns(state).map(c => `
    <section class="column" data-column="${c.state}">
      <h2>${c.state.replace("_", " ")} <span>${c.tasks.length}</span></h2>
      ${c.tasks.map(t => `<article class="card" data-id="${t.id}">
        <div class="meta">#${t.id} · ${t.priority}${t.repo ? " · " + esc(t.repo) : ""}</div>
        <div class="title">${esc(t.title)}</div>
        ${badges(state, t).map(b => `<div class="badge ${b.kind}">${{ run: "● ", blocked: "⛔ " }[b.kind] || "⚠ "}${esc(b.text)}</div>`).join("")}
        ${actionsFor(t).map(a => `<button data-action="${a}" data-id="${t.id}">${a}</button>`).join("")}
        </article>`).join("")}
    </section>`).join("");
}

const post = (url, body) => fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body || {}) });

export async function init() {
  const tick = async () => {
    try { render(await (await fetch("/api/state")).json()); } catch { /* daemon restarting */ }
  };
  document.getElementById("add").addEventListener("submit", async e => {
    e.preventDefault();
    const input = e.target.elements.input;
    const res = await post("/api/tasks", { input: input.value });
    if (res.ok) input.value = "";
    else alert((await res.json()).error);
    await tick();
  });
  document.getElementById("board").addEventListener("click", async e => {
    const b = e.target.closest("button[data-action]");
    if (!b) return;
    const body = b.dataset.action === "replan" ? { reason: prompt("What should change in the plan?") } : {};
    if (body.reason === null) return;
    const res = await post(`/api/tasks/${b.dataset.id}/${b.dataset.action}`, body);
    if (!res.ok) alert((await res.json()).error);
    await tick();
  });
  await tick();
  setInterval(tick, 3000);
}
