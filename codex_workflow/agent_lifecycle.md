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

## Readiness planning

For queues with changing dependencies or capacity, the read-only
`ready-work --plan PATH --json` command evaluates a UTF-8 JSON plan. Use
`--plan -` to read standard input. It never dispatches workers or reserves
ownership. A coordinator must reserve each selected claim before dispatch.
The plan contains `milestones` (id, producer, version), `signals` (id,
producer, version, state, and evidence for ready signals), `tasks` (id,
requires, eligible, resources), `capacity` (budget, charged, occupied), and
`claims` (task, inputs, state). Identifiers and versions are nonempty strings.

Signals must match the planned producer and version. A blocked or withdrawn
signal takes precedence over ready; progress is informational. All required
milestones must be ready. Claimed and uncertain tasks retain their resources
and consume capacity until reconciled. A completed claim suppresses replay
for the same input versions. Selection follows task order and reserves resources
within the proposal. Review deferred reasons and re-evaluate after a relevant
event or capacity change. Keep the existing approval and independent acceptance
gates.

Preplan an early handoff with its milestone ID, producer, version, evidence
location, release condition, named consumers, and the work forbidden before
release. Require the producer to report ready, blocked, or withdrawn with that
identity and evidence. Use an existing supported delivery channel. If early
delivery is unavailable, split the critical work at a terminal handoff.
Independent acceptance remains a separate gate.

In the plan, signal states are `ready`, `blocked`, `withdrawn`, and
`progress`. Ready signals require evidence. Claims use `claimed`,
`uncertain`, or `completed` and an input-version map such as
`{"design":"v1"}`. Keep uncertain claims until delivery and ownership are
reconciled. Reissue a withdrawn milestone with a new version. A late signal
for an old version cannot release a consumer.

### Optional handoff timing

Use `ready-work --plan PATH --track` only when local timing is wanted.
Without `--track` the planner does not write state. A tracked plan also
requires a random 32-character lowercase hexadecimal `queue_scope` that
stays with the logical queue. Do not derive it from a person, session, thread,
or machine. Every ready signal must include a nonempty `next_tasks` list
of tasks that require that milestone. The proposal includes an opaque
`run_id` for each tracked task.

After a real native start, record the matching claimed task and inputs in
the plan and include a handoff event, then run the tracked command again.
For example, the following fields supplement the complete plan.

```json
{"claims":[{"task":"T","inputs":{"design":"v1"},"state":"claimed"}],
 "handoff_events":[{"type":"started","run_id":"<returned run_id>",
                    "native_start":true,"at":"2027-01-01T07:00:00Z"}]}
```

The UTC timestamp is optional and defaults to the time of acknowledgement.
A proposal or uncertain send does not count as a start. Capacity, resource,
and ineligible waits come from the plan. To record a coordinator deferral
of an otherwise available proposal, use a `deferred` event with its
`run_id` and reason `approval` or `other`. A changed input or withdrawn
milestone invalidates the pending run.

An acknowledged start prevents the same tracked input from being proposed
again even if a stale plan omits its claim. The `started` reason records the
acknowledgement only. Reconcile ownership and completion separately. A new
input version may be proposed after existing ownership is reconciled.

`handoff-stats` reads aggregate counts and delays for acknowledged starts,
including median, p90, maximum, and wait reasons. The default local file is
`workflow-state/handoff-metrics.json` under the Codex home directory.
`--state PATH` overrides it for either command. State contains digests,
timestamps, opaque run IDs, and fixed reason codes, without raw identifiers or
evidence. Pending records expire after 30 days and closed or invalidated
records after 90 days on a tracked update. State size and record count are
bounded. The coordinator still owns permissions, reservations, and dispatch.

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
