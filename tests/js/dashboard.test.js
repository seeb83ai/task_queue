import { test } from "node:test";
import assert from "node:assert/strict";
import { COLUMNS, columns } from "../../src/tq/static/dashboard.js";

test("columns groups tasks by state in pipeline order", () => {
  const cols = columns({ tasks: [
    { id: 1, state: "new", title: "a" },
    { id: 2, state: "done", title: "b" },
    { id: 3, state: "new", title: "c" },
  ] });
  assert.deepEqual(cols.map(c => c.state), COLUMNS);
  assert.deepEqual(cols.find(c => c.state === "new").tasks.map(t => t.id), [1, 3]);
  assert.deepEqual(cols.find(c => c.state === "done").tasks.map(t => t.id), [2]);
});

test("terminal states other than done are not shown as columns", () => {
  const cols = columns({ tasks: [{ id: 1, state: "rejected" }] });
  assert.equal(cols.flatMap(c => c.tasks).length, 0);
});

import { actionsFor } from "../../src/tq/static/dashboard.js";

test("proposed tasks offer accept and reject", () => {
  assert.deepEqual(actionsFor({ state: "proposed" }), ["accept", "reject"]);
  assert.deepEqual(actionsFor({ state: "new" }), []);
});

import { badges } from "../../src/tq/static/dashboard.js";

test("badges show running agent and attention", () => {
  const state = { runs: [{ task_id: 1, role: "plan", result: "running" }] };
  assert.deepEqual(badges(state, { id: 1 }), [{ kind: "run", text: "plan" }]);
  assert.deepEqual(badges(state, { id: 2, attention: "waiting" }), [{ kind: "attention", text: "waiting" }]);
  assert.deepEqual(badges(state, { id: 3 }), []);
});

test("planned tasks offer approve and replan", () => {
  assert.deepEqual(actionsFor({ state: "planned" }), ["approve", "replan"]);
});

test("blocked tasks get a badge", () => {
  assert.deepEqual(badges({ runs: [] }, { id: 1, blocked: true }), [{ kind: "blocked", text: "blocked" }]);
});
