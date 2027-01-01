# Task status

Read a local snapshot before preparing a worker brief.

```text
python -B WORKFLOW_RUNTIME/workflow.py task-status --project PATH
python -B WORKFLOW_RUNTIME/workflow.py task-status --project PATH --git-only
```

The project defaults to the current directory. The checkout section reports the
Git root, branch, revision, local upstream tracking, changes and pending Git
operations. A detached checkout is reported by Git as `(detached)`. A missing
or unreadable checkout has state `unknown`. The change sample is limited to 25
entries. Upstream counts use local tracking refs and do not fetch.

By default the command also summarizes recorded checks in
`.task/check-evidence` under the checkout. Use `--evidence-dir PATH` for a
different directory. `--git-only` skips reading check records. Missing or
invalid records remain visible as unknown or as an invalid-record count.
The latest recorded outcome is shown separately from its revision comparison.
`revision_matches` means the recorded revision matches a clean checkout and
the record reports complete, stable, reusable inputs. Other inputs have not
been revalidated. A dirty checkout or incomplete record has unknown freshness,
and a different revision is stale. Use the check's own acceptance gate to
verify current inputs and required checks.

This command reads local state. It does not fetch, run checks, establish task
ownership, query a pull request, or authorize a mutation. Share only the
relevant fields and evidence references in a brief. Refresh affected state
after changes and perform required fresh gates before mutation or acceptance.
