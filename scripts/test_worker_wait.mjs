import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

const doc = await readFile(new URL("../codex_workflow/agent_lifecycle.md", import.meta.url), "utf8");
const example = doc.match(/```js\r?\n(function planWait[\s\S]*?)\r?\n```/);
assert.ok(example, "Worker wait example must be present");
const planWait = new Function(`${example[1]}\nreturn planWait;`)();

const first = {worker: "first", turn: "one"};
const second = {worker: "second", turn: "two"};
const active = pair => ({...pair, status: "active", certain: true});
const snapshot = (...workers) => ({complete: true, workers});

assert.equal(planWait([], null), "no_wait");
assert.equal(planWait([first], snapshot(active(first))), "wait_active");
for (const status of ["completed", "aborted"]) {
  assert.equal(planWait([first, second], snapshot(active(first), {...second, status, certain: true})), "collect");
}
assert.equal(planWait([first, second], snapshot(
  {...first, status: "completed", certain: true}, {...second, status: "aborted", certain: true},
)), "collect");
assert.equal(planWait([first], null), "reconcile");
assert.equal(planWait([first], {complete: false, workers: [active(first)]}), "reconcile");
assert.equal(planWait([first], {complete: "false", workers: [active(first)]}), "reconcile");
assert.equal(planWait([null], snapshot()), "reconcile");
assert.equal(planWait([{worker: "first"}], snapshot(active(first))), "reconcile");
assert.equal(planWait([first], snapshot({...active(first), certain: false})), "reconcile");
assert.equal(planWait([first], snapshot({...first, status: "active"})), "reconcile");
assert.equal(planWait([first], snapshot()), "reconcile");
assert.equal(planWait([first], snapshot(active({...first, turn: "other"}))), "reconcile");
assert.equal(planWait([first], snapshot({...first, status: "unknown"})), "reconcile");
assert.equal(planWait([first], snapshot(active(first), active(first))), "reconcile");
assert.equal(planWait([first, first], snapshot(active(first))), "reconcile");
assert.equal(planWait([first], snapshot(null)), "reconcile");
assert.equal(planWait([first, second], snapshot({...first, status: "completed", certain: true})), "reconcile");
assert.equal(planWait([first], snapshot(active(first), active(second))), "reconcile");
console.log("Worker wait example passed");
