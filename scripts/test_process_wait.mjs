import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

const doc = await readFile(new URL("../codex_workflow/agent_lifecycle.md", import.meta.url), "utf8");
const example = doc.match(/```js\r?\n(async function runOnce[\s\S]*?)\r?\n```/);
assert.ok(example, "Code Mode example must be present");

function load(tools) {
  return new Function("tools", `${example[1]}\nreturn {runOnce, collectProcess};`)(tools);
}

// Synthetic tool bounds and deadline; real callers use their current schema.
const bounds = () => ({deadlineMs: Date.now() + 60000, execYieldMs: 10000, waitYieldMs: 20000, minWaitMs: 5000});

{
  let starts = 0;
  const waits = [];
  const responses = [
    {session_id: 42, output: "middle"},
    {exit_code: 7, output: "failure"},
  ];
  const {runOnce} = load({
    async exec_command() { starts++; return {session_id: 42, output: "start"}; },
    async write_stdin(args) { waits.push(args); return responses.shift(); },
  });
  assert.deepEqual(await runOnce("example", bounds()), {
    state: "finished", exit_code: 7, output: ["start", "middle", "failure"],
  });
  assert.equal(starts, 1);
  assert.deepEqual(waits.map(w => [w.session_id, w.chars]), [[42, ""], [42, ""]]);
  assert.ok(waits.every(w => w.yield_time_ms >= 5000 && w.yield_time_ms <= 20000));
}

for (const response of [{output: "incomplete"}, null]) {
  let starts = 0;
  const {runOnce} = load({
    async exec_command() { starts++; return response; },
    async write_stdin() { assert.fail("no session to wait on"); },
  });
  assert.equal((await runOnce("example", bounds())).state, "unknown");
  assert.equal(starts, 1);
}
{
  const {runOnce} = load({
    async exec_command() { return {session_id: 9, output: "start"}; },
    async write_stdin() { throw new Error("transport failed"); },
  });
  assert.deepEqual(await runOnce("example", bounds()), {state: "unknown", session_id: 9, output: ["start"]});
}
for (const response of [null, {output: "partial"}, {session_id: 10, output: "mismatch"}]) {
  const {runOnce} = load({
    async exec_command() { return {session_id: 9, output: "start"}; },
    async write_stdin() { return response; },
  });
  const result = await runOnce("example", bounds());
  assert.equal(result.state, "unknown");
  assert.equal(result.session_id, 9);
}
for (const options of [{interactive: true}]) {
  const {runOnce} = load({
    async exec_command() { return {session_id: 3, output: "prompt"}; },
    async write_stdin() { assert.fail("must pause"); },
  });
  assert.deepEqual(await runOnce("example", {...bounds(), ...options}), {
    state: "pending", session_id: 3, output: ["prompt"],
  });
}
{
  const {runOnce, collectProcess} = load({
    async exec_command() { assert.fail("expired deadline must not start a command"); },
    async write_stdin() { assert.fail("expired deadline must not wait"); },
  });
  assert.deepEqual(await runOnce("example", {...bounds(), deadlineMs: 0}), {state: "not_started"});
  assert.deepEqual(await collectProcess({session_id: 3, output: "prompt"}, {...bounds(), deadlineMs: 0}), {
    state: "pending", session_id: 3, output: ["prompt"],
  });
}
{
  const {runOnce} = load({async exec_command() { return {exit_code: 0, output: "ok"}; }});
  assert.deepEqual(await runOnce("example", bounds()), {state: "finished", exit_code: 0, output: ["ok"]});
}
console.log("Process wait example passed");
