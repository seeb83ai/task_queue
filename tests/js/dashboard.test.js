import { test } from "node:test";
import assert from "node:assert/strict";
import { COLUMNS, columns, safeUrl, prLabel, linkChips } from "../../src/tq/static/dashboard.js";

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

test("finished tasks of the last week show in the done column, older ones disappear", () => {
  const now = Date.parse("2026-12-10T12:00:00Z");
  const cols = columns({ tasks: [
    { id: 1, state: "cancelled", updated_at: "2026-12-09T00:00:00+00:00" },
    { id: 2, state: "rejected", updated_at: "2026-12-08T00:00:00+00:00" },
    { id: 3, state: "failed", updated_at: "2026-12-07T00:00:00+00:00" },
    { id: 4, state: "done", updated_at: "2026-12-01T00:00:00+00:00" },
  ] }, now);
  assert.deepEqual(cols.find(c => c.state === "done").tasks.map(t => t.id), [1, 2, 3]);
});

test("finished tasks other than done get a label", () => {
  assert.deepEqual(badges({}, { state: "cancelled" }), [{ kind: "final", text: "Cancelled" }]);
  assert.deepEqual(badges({}, { state: "done" }), []);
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

import { detailActions, limitsText, attachCommand, runtime, prsFor } from "../../src/tq/static/dashboard.js";

test("detail actions depend on state, attention and pause", () => {
  assert.deepEqual(detailActions({ state: "planned", paused: 0 }), ["approve", "replan", "pause", "cancel"]);
  assert.deepEqual(detailActions({ state: "implementing", paused: 1, attention: "x" }), ["retry", "resume", "cancel"]);
  assert.deepEqual(detailActions({ state: "done", paused: 0 }), []);
  assert.deepEqual(detailActions({ state: "approved", paused: 0, attention: "blocker cancelled: task 5; ..." }),
    ["unblock", "retry", "pause", "cancel"]);
});

test("limits text", () => {
  assert.equal(limitsText({ limits: { plan: [1, 2], implement: [3, 5] } }), "plan 1/2 · implement 3/5");
});

test("limits text shows the daily run cap", () => {
  assert.equal(limitsText({ limits: { plan: [0, 2], "runs/24 h": [12, 40] } }), "plan 0/2 · runs/24 h 12/40");
});

test("limits text says why no new session starts", () => {
  assert.equal(limitsText({ limits: { plan: [0, 2] }, throttled: "152 runs in 24 h" }),
    "plan 0/2 · no new sessions: 152 runs in 24 h");
  assert.equal(limitsText({ limits: { plan: [0, 2] }, throttled: null }), "plan 0/2");
});

test("attach command uses the session id", () => {
  assert.equal(attachCommand({ session_id: "ab12" }), "claude attach ab12");
  assert.equal(attachCommand({ session_id: null }), "");
});

test("runtime in minutes", () => {
  assert.equal(runtime({ started_at: "2026-01-01T10:00:00+00:00" }, Date.parse("2026-01-01T10:42:00Z")), "42m");
  assert.equal(runtime({ started_at: "2026-01-01T10:00:00+00:00" }, Date.parse("2026-01-01T12:05:00Z")), "2h 5m");
});

test("prs of a task", () => {
  assert.deepEqual(prsFor({ prs: [{ id: 1, task_id: 2 }, { id: 3, task_id: 4 }] }, 2).map(p => p.id), [1]);
});

test("approving tasks show in the approved column", () => {
  const cols = columns({ tasks: [{ id: 1, state: "approving" }] });
  assert.deepEqual(cols.find(c => c.state === "approved").tasks.map(t => t.id), [1]);
});

test("a failed approval offers approve to resume it", () => {
  assert.deepEqual(actionsFor({ state: "approving", error: "approve failed: x" }), ["approve"]);
  assert.deepEqual(actionsFor({ state: "approving" }), []);
});

import { runStatus } from "../../src/tq/static/dashboard.js";

test("runStatus", () => {
  const now = Date.parse("2026-12-10T12:00:00Z");
  const rl = { result: "rate_limited" };
  assert.equal(runStatus(rl, {}, { rate_limited_until: "2026-12-10T13:00:00Z" }, now), "rate limited until 2026-12-10T13:00:00Z");
  assert.equal(runStatus(rl, {}, { rate_limited_until: "2026-12-10T11:00:00Z" }, now), "rate limited, resumes when usage drops");
  assert.equal(runStatus(rl, {}, { rate_limited_until: null }, now), "rate limited, resumes when usage drops");
  assert.equal(runStatus({ result: "running" }, { attention: "waiting for you: x" }, {}, now), "waiting for you");
  assert.equal(runStatus({ result: "running" }, {}, {}, now), "working");
});

test("badges shows rate limited instead of run badge", () => {
  const state = { runs: [{ task_id: 1, result: "rate_limited" }] };
  assert.deepEqual(badges(state, { id: 1, state: "implementing" }), [{ kind: "limited", text: "rate limited" }]);
});

test("repoOptions: auto discover first, selected marked, names escaped", async () => {
  const { repoOptions } = await import("../../src/tq/static/dashboard.js");
  const html = repoOptions(["api", "a<b"], "api");
  assert.ok(html.startsWith('<option value="">auto discover</option>'));
  assert.match(html, /<option value="api" selected>api<\/option>/);
  assert.match(html, /a&lt;b/);
  assert.doesNotMatch(repoOptions(["api"], ""), /selected/);
});

test("a task in backoff shows a quiet retry badge, not an attention", () => {
  const task = { id: 1, state: "new", attempts: 2, cause: "start_failed", retry_at: "2026-12-08T10:40:00+00:00", attention: null };
  const now = Date.parse("2026-12-08T10:35:00Z");
  const [b] = badges({ retries: 3 }, task, now);
  assert.equal(b.kind, "limited");
  assert.match(b.text, /^retrying 2\/3 at \d\d:\d\d: start_failed$/);
  assert.deepEqual(badges({}, { ...task, attention: "asks you" }, now).map(x => x.kind), ["attention"]);   // used up: attention only
  assert.deepEqual(badges({}, { ...task, retry_at: null }, now), []);
  assert.deepEqual(badges({}, task, Date.parse("2026-12-08T10:41:00Z")), []);   // the retry time has passed
  assert.deepEqual(badges({}, { ...task, retry_at: "garbage" }, now), []);
});

import { rebasesText } from "../../src/tq/static/dashboard.js";

test("rebasesText shows tq's rebases with the agent count", () => {
  assert.equal(rebasesText({}), "–");
  assert.equal(rebasesText({ rebases: 2 }), "2");
  assert.equal(rebasesText({ rebases: 3, rebase_agents: 1 }), "3 (1 agent)");
});

test("safeUrl only lets http(s) through", () => {
  assert.equal(safeUrl("javascript:alert(1)"), "");
  assert.equal(safeUrl("fake://x"), "");
  assert.equal(safeUrl(""), "");
  assert.equal(safeUrl(undefined), "");
  assert.equal(safeUrl("https://a/b"), "https://a/b");
});

test("prLabel uses # for GitHub and ! for GitLab MRs", () => {
  assert.equal(prLabel({ repo: "api", number: 3, url: "https://github.com/o/r/pull/3" }), "api#3");
  assert.equal(prLabel({ repo: "api", number: 12, url: "https://gl/g/p/-/merge_requests/12" }), "api!12");
});

test("linkChips: ticket first, PRs without number skipped, unsafe urls get no link", () => {
  const state = { prs: [
    { task_id: 1, repo: "api", number: 12, url: "https://github.com/o/r/pull/12", state: "ready" },
    { task_id: 1, repo: "web", number: null, url: null, state: "planned" },
    { task_id: 1, repo: "fk", number: 2, url: "fake://x/2", state: "draft" },
    { task_id: 2, repo: "other", number: 9, url: "https://x/9", state: "ready" },
  ] };
  const chips = linkChips(state, { id: 1, ext_ref: "o/r#5", ext_url: "https://github.com/o/r/issues/5" });
  assert.deepEqual(chips.map(c => [c.kind, c.text, c.url]), [
    ["ticket", "o/r#5", "https://github.com/o/r/issues/5"],
    ["pr", "api#12", "https://github.com/o/r/pull/12"],
    ["pr", "fk#2", ""],
  ]);
  assert.equal(chips[1].title, "api PR 12 · ready");
  assert.deepEqual(linkChips(state, { id: 2 }).map(c => c.kind), ["pr"]);
});
