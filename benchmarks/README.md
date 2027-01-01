# More benchmark coverage

The existing [light benchmark](../light_benchmark/README.md) is a useful first
test of `codex_workflow`. Adding more benchmarks would give a clearer picture of
how well the workflow performs in different situations.

More tests also increase the probability of finding weaknesses and useful
improvements. Different tasks and AI providers may expose problems in routing,
coordination, context handoffs, token usage, or tool use that a single benchmark
cannot reveal.

Useful additions could include:

- different task types, such as bug fixes, features, refactors, and research;
- small and large repositories;
- short tasks and long-context tasks;
- more models and AI providers, including OpenAI, Anthropic, Google, xAI, Z.AI,
  and local/open-weight models;
- comparisons between no workflow and the Light, Medium, and Heavy routes.

To keep comparisons useful, each benchmark should use the same task, prompt,
tools, and acceptance checks whenever possible. Results should record the exact
model, provider, workflow version, completion status, time, and token usage.

This broader coverage could help identify which parts of the workflow already
work well and where future changes would have the greatest impact.

## Synthetic token-report benchmark

Run `python scripts/benchmark_deployment_token_report.py --runs 3` from the
repository root. The script generates disposable journals with 100 parent input
tokens, 30 and 20 child input tokens, and two copies of the parent event. It
checks that the raw total is 350 and the attributed table and profile total is
150. The reported median times include Python process startup. This fixture
measures local report processing only and does not measure model quality,
subscription usage, billing, or quota.
