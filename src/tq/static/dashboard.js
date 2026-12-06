// Pure functions are exported for `node --test`; init() wires the DOM.
export const COLUMNS = ["proposed", "new", "planning", "planned", "approved",
  "implementing", "in_review", "mergeable", "done"];

export function columns(state) {
  return COLUMNS.map(s => ({ state: s, tasks: state.tasks.filter(t => t.state === s) }));
}

const esc = s => String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

function render(state) {
  document.getElementById("board").innerHTML = columns(state).map(c => `
    <section class="column" data-column="${c.state}">
      <h2>${c.state.replace("_", " ")} <span>${c.tasks.length}</span></h2>
      ${c.tasks.map(t => `<article class="card" data-id="${t.id}">
        <div class="meta">#${t.id} · ${t.priority}${t.repo ? " · " + esc(t.repo) : ""}</div>
        <div class="title">${esc(t.title)}</div></article>`).join("")}
    </section>`).join("");
}

export async function init() {
  const tick = async () => {
    try { render(await (await fetch("/api/state")).json()); } catch { /* daemon restarting */ }
  };
  await tick();
  setInterval(tick, 3000);
}
