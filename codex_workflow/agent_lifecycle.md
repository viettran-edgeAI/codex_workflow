# Agent Capacity and Lifecycle

Use as the main agent before creating or resuming workers in Medium, Heavy,
installation, or deployment closure. Apply the current session's tool schema
and capacity; worker role definitions do not require resident workers.
Current Codex CLI and app sessions have a platform limit of four concurrent
agents including the main (2026-10-21), leaving at most three worker turns.

## Capacity

- Convert applicable session, tool, and effective platform limits to worker
  budgets, then use the lowest. A limit stated as total agents includes the
  main; four total slots allow three workers. A limit explicitly excluding the
  main is already a worker budget.
  If no capacity is exposed, start with at most three workers and reduce that
  budget on a capacity rejection. Do not probe by launching excess workers.
- Distinguish active-turn limits from open-thread limits. An idle or completed
  worker may still occupy an open-thread slot. Count all workers charged to the
  session, including retained workers and descendants outside the current set.
  If occupancy semantics are unspecified, count retained threads until the host
  confirms their capacity is reusable. Keep workflow workers as direct children
  of the main.
- Choose total task count for coverage and ownership, then fit simultaneous
  work into available capacity. Queue overflow; a larger task set does not
  require all its workers to coexist. Platform configuration cannot override a
  stricter session limit. Do not raise limits to make a route work.
- When open threads consume slots and no release operation exists, plan room
  for all required roles before starting optional support. Roles depend on the
  task: reserve Tester only when independent verification is required, and
  Archivist for installation or substantive deployment closure. A Heavy
  deployment needing Executor, Tester, and Archivist must leave room for all
  three identities. Leave future slots unallocated until needed, reuse matching
  roles, and limit optional support to the remaining capacity.
  If required roles cannot fit and slots cannot be released, report that
  capability blocker before starting work that depends on them.

## Dispatch and Release

1. Keep a compact working queue of Task IDs, role, ownership, dependencies,
   worker identity, and state. Use retained context, not a new durable ledger.
2. Dispatch ready, independent tasks together up to available capacity. Wait
   for their reports using lifecycle events or an appropriate wait. Save each
   compact report and its evidence references before releasing the worker.
3. Reuse an idle worker only for compatible work in the same role. Send a full
   capsule with a new Task ID for a new package; a continuation keeps its Task
   ID and receives only the delta. Independent Explorer or Investigator angles
   on the same question require fresh worker contexts, full capsules, and
   distinct Task IDs, including across waves. Do not reuse a context containing
   another angle's findings as independent coverage. If a fresh context cannot
   be admitted, queue that angle or report the coverage gap for the main's
   sufficiency decision. Preserve Executor/Tester separation; do not relabel a
   worker to change its role.
4. Release workers that are no longer needed before creating replacements or
   changing role mix. If the host exposes `close_agent` or an equivalent thread
   release, close finished workers and confirm release before reusing their
   slots. Completion alone is insufficient for an open-thread limit. With an
   active-turn limit, a terminal turn releases its running slot; keep the idle
   identity only when useful and use the host's supported follow-up operation.
   Interruption is not proof of thread release; neither is runtime unloading.
5. Start the next queued tasks as capacity becomes available. A research set
   can span several waves; preserve independent searches and compare the full
   required set once before deciding. Never wait for an unstarted queued task
   as a condition for freeing the slots it needs.

For example, seven independent tasks under four total slots run in waves of
at most three, three, and one worker when slots can be released or compatible
workers reused. With one releasable worker slot, Heavy can run an Executor,
save its report and release its slot, then create an independent Tester.
If repair is needed after closing the Executor, recreate the same role
with its task capsule, current state, and failure evidence; do the same for a
closed Tester on recheck. Worker identity retention must not block progress.

## Long-running command waits

Start a command once and retain the complete tool result, including its session
ID and exit code. Prefer a supported exit notification. Otherwise wait on the
same session using a duration allowed by the actual tool schema and bounded by
the operation's deadline. Long waits can return early on output or exit. Avoid
repeated short empty polls. An empty wait window does not establish failure.

In Code Mode, the example below uses `exec_command` and `write_stdin` when
those tools are available. Supply the yield bounds from their current schemas
and an absolute deadline appropriate to the operation. If the host imposes an
outer request timeout, allow enough time for the inner wait. Use the host's supported
equivalent elsewhere. Keep interactive sessions available for input.

```js
async function runOnce(cmd, {interactive = false, deadlineMs, execYieldMs, waitYieldMs, minWaitMs}) {
  if (![deadlineMs, execYieldMs, waitYieldMs, minWaitMs].every(Number.isFinite) ||
      execYieldMs <= 0 || minWaitMs <= 0 || waitYieldMs < minWaitMs) {
    throw new TypeError("Supply valid bounds from the current tool schemas");
  }
  if (deadlineMs - Date.now() < execYieldMs) return {state: "not_started"};
  let r;
  try {
    r = await tools.exec_command({cmd, yield_time_ms: execYieldMs, ...(interactive ? {tty: true} : {})});
  } catch {
    return {state: "unknown"};
  }
  return await collectProcess(r, {interactive, deadlineMs, waitYieldMs, minWaitMs});
}

async function collectProcess(r, {interactive = false, deadlineMs, waitYieldMs, minWaitMs}) {
  const output = [];
  let lastId;
  for (;;) {
    if (!r || typeof r !== "object") return {state: "unknown", session_id: lastId, output};
    if (r.output) output.push(r.output);
    if (Number.isInteger(r.exit_code)) return {state: "finished", exit_code: r.exit_code, output};
    const id = r.session_id;
    if (id == null || (lastId != null && id !== lastId)) return {state: "unknown", session_id: lastId, output};
    lastId = id;
    const remaining = deadlineMs - Date.now();
    if (interactive || remaining < minWaitMs) return {state: "pending", session_id: id, output};
    try {
      r = await tools.write_stdin({session_id: id, chars: "", yield_time_ms: Math.min(waitYieldMs, remaining)});
    } catch {
      return {state: "unknown", session_id: id, output};
    }
  }
}
```

A finished result with exit code zero indicates success. Preserve nonzero
codes and diagnostics. For `pending`, retain the ID and output and continue on
that session when appropriate. For `unknown`, inspect the existing operation
before considering a new execution. A transport error or incomplete result
does not prove the command stopped. Never relaunch a cleanup-bearing or other
non-idempotent command to recover its output. Only report a command timeout
when the command itself reports one. Use the matching wait for each handle:
`write_stdin` for a process session, `functions.wait` for a running Code Mode
cell, and the native worker wait for a worker.

## Worker readiness

When a completion races with a wait or its set is uncertain, make one read-only
observation of the relevant outstanding turns using the host's supported
capabilities. Match the worker and turn exactly when the host exposes both.
Collect terminal reports first, including aborted turns, and confirm native
ownership and release separately. Reconcile missing, mismatched or uncertain
observations through the native lifecycle before waiting. Only wait on confirmed
active work. A turn may finish after the observation, so use the native wait
result to confirm what happened. An empty set needs no wait.

The example uses a synthetic snapshot to illustrate the decision. Its fields
are not a platform API. Build such a snapshot only from verified observations;
mark it incomplete when the host cannot establish the required identity or
state.

```js
function planWait(outstanding, snapshot) {
  if (!Array.isArray(outstanding)) return "reconcile";
  if (outstanding.length === 0) return "no_wait";
  if (snapshot?.complete !== true || !Array.isArray(snapshot.workers)) return "reconcile";
  const seen = new Set();
  let terminal = false;
  for (const pair of outstanding) {
    const {worker, turn} = pair ?? {};
    if (typeof worker !== "string" || !worker || typeof turn !== "string" || !turn) return "reconcile";
    const key = JSON.stringify([worker, turn]);
    if (seen.has(key)) return "reconcile";
    seen.add(key);
    const matches = snapshot.workers.filter(w => w?.worker === worker && w?.turn === turn);
    if (matches.length !== 1 || matches[0].certain !== true) return "reconcile";
    const {status} = matches[0];
    if (status === "completed" || status === "aborted") terminal = true;
    else if (status !== "active") return "reconcile";
  }
  if (snapshot.workers.length !== seen.size) return "reconcile";
  return terminal ? "collect" : "wait_active";
}
```

Carry progress and the last reviewed checkpoint across follow-ups of the same
Task ID and defect. Keep independent tasks separate. Assess progress against
the remaining acceptance criteria and record distinct failed approaches before
declaring a reasoning stall. A large task making material progress can continue.
Response counts or elapsed time alone do not establish a stall. Reconcile an
unresolved handoff and confirm ownership release before assigning remaining work.

## Capacity Failure and Closure

On a capacity rejection, preserve successful dispatches and reports, queue the
rejected task, and stop spawning until a turn finishes under an active-turn cap
or thread release is confirmed under an open-thread cap. Retry only after that
capacity change; do not repeat an unchanged spawn or treat slot exhaustion as a
worker's evidence-free response. If the
host offers no release operation, reuse compatible idle workers when possible.
If a required role still cannot run, report the exact capability blocker and
unfinished work without claiming completion or changing route ownership.
Medium keeps production and verification with the main; Heavy keeps them with
Executors and Testers even under reduced capacity.

Before installation documentation or substantive deployment closure, collect
relevant reports and admit one Archivist within the active budget. Under an
active-turn cap, completed turns suffice even when their threads are retained
and no close operation exists. Close finished threads only when an applicable
open-thread cap requires their release and the host supports that operation.
Create required roles only when their tasks are ready. Wait for the required
documentation and reporting handoff, preserve it, and release the Archivist if
supported.
