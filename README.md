<h3 align="center"><big><big><strong>SIMPLE&emsp;&emsp;───&emsp;&emsp;EASY&emsp;&emsp;───&emsp;&emsp;EFFICIENT</strong></big></big></h3>
<p align="center"><small>&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;(to use)&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;(to install)&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;(token consumption)</small></p>
<hr>

![Workflow illustration](illustration.png)

Built for token-efficient agent orchestration, with swarm execution, persistent context support, and compact knowledge handoffs between agents. `agent_docs/` provides durable project memory for goals, architecture, decisions, progress, and session handoffs.

> ⭐ For lightweight tasks, it won’t overdo things. Light route is default.

## 1. Quick installation ⚙️
### Open Codex CLI / Codex app from your project directory

Change permision to `approve for me` or `full access`.
▶️ Send:
```text
Download and extract the latest `codex_workflow-<version>.zip` asset from https://github.com/viettran-edgeAI/codex_workflow/releases. Verify it against `SHA256SUMS`, then read the bundled `codex_workflow/operate/bootstrap.md` and follow it to complete the initial installation.
```
> ⭐ Recommended: use 5.6 Luna xhigh for installation. 

🔄 Restart Codex after installation

The initial bootstrap will include creating the project documentation framework `agent_docs/` using `archivist` subagent. Once that bootstrap is complete, the current project is ready to use. Whenever you need to install this workflow for a new project, simply open Codex and send: `codex_workflow --install`

> Requires Python 3.11 or newer for deterministic lifecycle operations.

**Note:** If you cannot upgrade directly to a newer version. Run `codex_workflow --remove` to uninstall it first, then install the newer version.

## 2. Workflow usage 

### This workflow has 3 routes:
- Light route: No workflow mode, minimal context.
- Heavy route: Delegate bounded production and verification to Executors and Testers, with Explorer for context, Investigator for solution research, and Archivist for documentation. The main agent owns orchestration, synthesis, and decisions.
- Medium route: Use Explorer, Investigator, and Archivist for read-only discovery, solution research, and documentation while the main agent handles implementation and verification. Choose this route when you want workflow-mode context support without delegating production work, like front-end design, visualization, or 3D works, but it will burn tokens faster than Heavy route.

### Optional Fast tier for Luna workers

By default the workflow leaves service tiers to the host. To opt in, add this
instruction to your user-level `~/.codex/AGENTS.md`

```text
Use Fast for newly created Codex Workflow Luna workers when the active native
OpenAI model catalog and spawn_agent schema both support priority.
```

On hosts that support it, you may also need to enable the tool field in your
own `~/.codex/config.toml` under `[features.multi_agent_v2]`.

```toml
expose_spawn_agent_service_tier = true
```

Some hosts may require `tool_namespace = "agents"` in the same table. Use it
only if your host supports and needs it. Start a new session after changing
host configuration. The workflow preserves these explicit settings and does
not enable them for you. It requests `priority` only for an exact Luna model
advertising that tier and when the tool exposes the field. Missing support
leaves the tier unspecified. Existing workers, the director, and other model
families keep their current behavior. Fast availability and charges depend on
the plan and model, and may consume usage allowance faster.

### How to use
- Normally, for simple work, general Q&A, you don't need to do anything. `light route` is the default route.
- Medium and Heavy retain a fast path for standalone questions, searches,
  read-only research, and small bounded tasks. These tasks do not trigger
  deployment intake, automatic project-document updates, or closure reporting.
  Research supporting an active deployment remains part of that deployment.

--------------------------------
- When starting a new task, tell Codex :
```text
use medium/heavy route. [your task description]
```
Or continue a task that was already underway in the previous session: 
```text
use medium/heavy route. Continue ongoing work.
```
> Codex stays on the selected route until you change it

---------------
> **⭐ Recommendation:** Assign very large and complex tasks to the `heavy route` to make the most of its capabilities and maximize token usage savings. Don't hesitate to choose Sol xhigh / Astra high for this route. Using much lower reasoning efforts will not actually save tokens and will severely reduce its coordination capabilities.

In Heavy, workers return compact evidence-linked reports directly to the main
agent through Codex's parent-child result channel. The main batches related
workers and makes one decision after the relevant reports arrive.

**Current Codex CLI and app platform limit (2026-10-21): a single session can
run at most four agents in parallel, including the main agent.** This leaves
at most three simultaneous subagents. Medium and Heavy queue further tasks,
reuse workers, and start later roles after active turns finish. Hosts that also limit
open threads may require closing finished threads when supported. See
[agent capacity and lifecycle](codex_workflow/agent_lifecycle.md).
![Heavy route](heavy_route_structure.png)

*Heavy route*

What's special about the system:

- Built-in project memory in Medium and Heavy: `agent_docs/` keeps project goals, architecture, progress, decisions, and the latest handoff across sessions. Its framework instructions live in those route documents.
- Flexibility: The system doesn't force the main agent into a rigid process: requiring coordination in this way, that way... It provides it with resources and power (specialized agents) and fine-tuning and guidance based on hundreds of trials.
- Fine-tuned balance: Main agent's control <---> costs & task completion capabilities. based on analysis and observation, not on feeling. 
- Knowledge distribution: Each task package from the main agent to the workers includes a task completion guide.
- Batching guidelines prevent excessive main agent rollout.
- For difficult or broad questions, parallel workers (e.g., 2, 3, or more) are
  recommended when independent angles can improve coverage and result quality.
  The main chooses roles and counts per bounded question. Narrow questions can
  use one worker; larger sets run in capacity-sized waves with complementary
  independent search angles.
- Workflow policy lives in the managed user-level `~/.codex/AGENTS.md` region;
  each project `AGENTS.md` remains native, project-owned personalization.
- Worker reports preserve material evidence while referencing bulky logs and artifacts instead of copying them.
- The **Senior Executor** serves as a fallback for exceptionally difficult problems where stronger reasoning is required.
- Addresses the issue of the main agent waking up workers too often.
- Built-in token report: End-of-session token statistics for each agent, allowing you to monitor how much each agent rolls out and how they use their tokens.
......

## Light benchmark
**Batching guidelines** techniques(since 1.1.3 version) significantly reduce the main agent's rollout, which in turn reduces the main agent's cached input tokens, a major component of the operation cost, see **New workflow** below :

![Light benchmark analysis](light_benchmark/analysis.png)

The current benchmark is an initial case study. See the
[benchmark coverage proposal](benchmarks/README.md) for ideas on testing more
tasks and AI providers.

## 3. More details 

Send these exact commands to Codex from the relevant project directory:

| Command | Purpose |
| --- | --- |
| `codex_workflow --install` | Install workflow in the current project and initialize its documentation framework. |
| `codex_workflow --check-update` | Check for a newer release without installing it. |
| `codex_workflow --version` | Report the currently installed workflow version. |
| `codex_workflow --update` | Install a newer release for the user and current project, or bring the current project up to an already installed release. |
| `codex_workflow --remove` | Remove the installed workflow after a destructive dry-run and confirmation. |

For the complete architecture, route, lifecycle, ownership, safety, and release
analysis, see [workflow_breakdown.md](workflow_breakdown.md).
