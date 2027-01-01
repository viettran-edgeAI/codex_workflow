# Check result evidence

The installed `runtime/check_evidence.py` records input-bound check results.
It requires Python 3.11+ and Git. Commands are passed as argv without a shell.
Keep the evidence directory available to authorized reviewers and outside
any profile or scratch directory that cleanup may remove.

## Reuse and freshness

Use `ensure` for repeatable checks. It reuses matching evidence or runs the
command when evidence is missing or stale. Use `inspect` with the same
arguments to see the decision without running anything. Replace the example
version with the actual version.

    python -B WORKFLOW_RUNTIME/check_evidence.py ensure --evidence-dir .task/check-evidence --check unit --root . --inputs-complete --tool-version python=3.13 -- python -B -m unittest discover -s tests
    python -B WORKFLOW_RUNTIME/check_evidence.py gate --evidence-dir .task/check-evidence --root . --check unit

The result includes the record and optional log reference. A nonzero result
blocks acceptance. A launcher failure supersedes an older pass. If storage
fails, do not trust earlier records. A check whose inputs change during the
run is unstable and cannot pass. Use `--fresh-required` for a mandatory fresh
check even if prior evidence matches. Use `run` to explicitly execute a
reviewed command.

The record binds the revision, changed files, command, platform, tool
versions and declared inputs. Declare ignored or external files with
repeatable `--input PATH`, other relevant versions with
`--dependency NAME=VERSION`, and non-secret environment names with
`--env NAME`. Environment values are fingerprinted. Supply
`--inputs-complete` only after accounting for external inputs. Without it,
evidence cannot pass or be reused. For a secret-bearing environment
variable use `--sensitive-env NAME`, which records presence only and
disables reuse. Never pass secrets in commands or log output.

## Test cleanup

Run tests and cleanup separately. Clean only task-owned resources. Bind
cleanup to the actual test attempt, then require both checks at the gate.
The cleanup command below uses exit code 75 for a resolved-later blocker.

    python -B WORKFLOW_RUNTIME/check_evidence.py ensure --evidence-dir .task/check-evidence --check cleanup --cleanup-for unit --root . --inputs-complete --tool-version python=3.13 --blocked-exit-code 75 -- python -B cleanup_owned_profile.py
    python -B WORKFLOW_RUNTIME/check_evidence.py retry-cleanup --evidence-dir .task/check-evidence --check cleanup --cleanup-for unit --root . --inputs-complete --tool-version python=3.13 --blocked-exit-code 75 -- python -B cleanup_owned_profile.py
    python -B WORKFLOW_RUNTIME/check_evidence.py gate --evidence-dir .task/check-evidence --root . --check unit --check cleanup --require-cleanup cleanup=unit

Retry only after resolving a recorded blocker. A retry preserves prior
records and must match the original command, inputs and test attempt. A new
test attempt requires new cleanup, even when its inputs match. If the
command or ownership changed, review it and use an explicit `run`. Never
terminate another process to release a resource.

## Independent acceptance

Share the exact `ensure` argv, check ID and record reference with the main
agent and Tester. Reuse matching evidence, run affected checks after changes,
and gate all required checks. The Tester independently assesses coverage,
current inputs and mandatory gates. A record alone does not establish
adequate coverage. Run the gate again after cleanup.

## First-run check diagnostics

For long or high-output checks, keep detailed diagnostics from the first run
in task scratch before output is truncated. Preserve the command's exit code.
Exclude secrets and sensitive data before writing or sharing; if full capture
is unsafe, retain safe details and report the gap. Short checks with complete
output need no extra file.

Return the check, input state, outcome, duration and counts when available,
failing cases and a log reference. Read only relevant excerpts. Share
references through the main agent or a sanitized excerpt if access is
unavailable. Repeat only affected checks after changed inputs or environment,
a fix, suspected flakiness, missing diagnostics, or a required fresh result.
Keep logs through diagnosis and acceptance, then follow task cleanup rules.
