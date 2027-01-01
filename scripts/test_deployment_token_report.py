"""Behavioral tests for the deployment-token-report skill."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (
    ROOT
    / "codex_workflow"
    / "skills"
    / "deployment-token-report"
    / "scripts"
    / "report_tokens.py"
)


def metadata(
    session_id: str,
    timestamp: str,
    *,
    parent: str | None = None,
    task: str | None = None,
    role: str | None = None,
    guardian: bool = False,
) -> dict[str, object]:
    source: object = "cli"
    thread_source = "user"
    if guardian:
        source = {"subagent": {"other": "guardian"}}
        thread_source = "subagent"
    elif parent is not None:
        source = {
            "subagent": {
                "thread_spawn": {
                    "parent_thread_id": parent,
                    "depth": 1,
                    "agent_path": task,
                    "agent_nickname": "fixture",
                    "agent_role": role,
                }
            }
        }
        thread_source = "subagent"
    return {
        "timestamp": timestamp,
        "type": "session_meta",
        "payload": {
            "id": session_id,
            "session_id": session_id,
            "timestamp": timestamp,
            "source": source,
            "thread_source": thread_source,
        },
    }


def user_message(timestamp: str, text: str) -> dict[str, object]:
    return {
        "timestamp": timestamp,
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        },
    }


def assistant_message(timestamp: str, text: str) -> dict[str, object]:
    return {
        "timestamp": timestamp,
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        },
    }


def usage(
    timestamp: str,
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    *,
    api_shape: bool = False,
) -> dict[str, object]:
    last: dict[str, object] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    if api_shape:
        last["input_tokens_details"] = {"cached_tokens": cached_tokens}
    else:
        last["cached_input_tokens"] = cached_tokens
    return {
        "timestamp": timestamp,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"last_token_usage": last},
        },
    }


class DeploymentTokenReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.sessions = Path(self.temporary.name) / "sessions" / "2026" / "08" / "23"
        self.sessions.mkdir(parents=True)
        self.root_id = "root-session"
        self.explorer_id = "explorer-session"
        self.closure_id = "closure"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write_session(
        self,
        session_id: str,
        records: list[dict[str, object]],
        *,
        incomplete_tail: bool = False,
    ) -> None:
        path = self.sessions / f"rollout-2026-08-23T10-00-00-{session_id}.jsonl"
        rendered = "".join(json.dumps(record) + "\n" for record in records)
        if incomplete_tail:
            rendered += '{"timestamp":'
        path.write_text(rendered, encoding="utf-8")

    def build_fixture(self) -> None:
        self.write_session(
            self.root_id,
            [
                metadata(self.root_id, "2026-08-23T09:00:00Z"),
                user_message("2026-08-23T09:00:01Z", "older request"),
                usage("2026-08-23T09:59:59Z", 999, 900, 99),
                user_message("2026-08-23T10:00:00Z", "deployment request"),
                assistant_message(
                    "2026-08-23T10:00:20Z",
                    "<!-- codex-workflow-deployment-start: major_task -->\nStarting.",
                ),
                usage("2026-08-23T10:01:00Z", 100, 60, 20),
                usage("2026-08-23T10:05:00Z", 200, 150, 30),
            ],
        )
        self.write_session(
            self.explorer_id,
            [
                metadata(
                    self.explorer_id,
                    "2026-08-23T10:00:30Z",
                    parent=self.root_id,
                    task="/root/context",
                    role="explorer",
                ),
                assistant_message(
                    "2026-08-23T10:00:31Z",
                    "Project context is ready.",
                ),
                usage("2026-08-23T10:01:30Z", 50, 40, 10),
            ],
            incomplete_tail=True,
        )
        self.write_session(
            "executor-one",
            [
                metadata(
                    "executor-one",
                    "2026-08-23T10:02:00Z",
                    parent=self.root_id,
                    task="/root/implementation_a",
                    role="default_executor",
                ),
                usage("2026-08-23T10:02:30Z", 75, 60, 15),
            ],
        )
        self.write_session(
            "executor-two",
            [
                metadata(
                    "executor-two",
                    "2026-08-23T10:03:00Z",
                    parent=self.root_id,
                    task="/root/implementation_b",
                    role="default_executor",
                ),
                usage("2026-08-23T10:03:30Z", 25, 10, 5, api_shape=True),
            ],
        )
        self.write_session(
            "tester-nested",
            [
                metadata(
                    "tester-nested",
                    "2026-08-23T10:03:40Z",
                    parent="executor-one",
                    task="/root/implementation_a/verify",
                    role="tester",
                ),
                usage("2026-08-23T10:04:00Z", 30, 20, 8),
            ],
        )
        self.write_session(
            self.closure_id,
            [
                metadata(
                    self.closure_id,
                    "2026-08-23T10:04:30Z",
                    parent=self.root_id,
                    task="/root/archivist_major_task",
                    role="archivist",
                ),
                usage("2026-08-23T10:05:30Z", 10, 5, 2),
            ],
        )
        self.write_session(
            "guardian",
            [
                metadata(
                    "guardian",
                    "2026-08-23T10:02:00Z",
                    guardian=True,
                ),
                usage("2026-08-23T10:02:30Z", 5000, 5000, 5000),
            ],
        )

    def run_report(
        self, *extra: str, deployment_id: str = "major_task"
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--deployment-id",
                deployment_id,
                "--sessions-root",
                str(self.sessions.parents[2]),
                "--caller-session-id",
                self.closure_id,
                "--end-time",
                "2026-08-23T10:06:00Z",
                *extra,
            ],
            check=False,
            capture_output=True,
            text=True,
        )

    def test_compiles_scoped_six_column_report(self) -> None:
        self.build_fixture()
        completed = self.run_report("--format", "json")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(completed.stdout)
        self.assertEqual(
            [row["agent"] for row in report["rows"]],
            [
                "explorer",
                "default_executor",
                "tester",
                "archivist",
                "main agent",
            ],
        )
        by_agent = {row["agent"]: row for row in report["rows"]}
        self.assertEqual(
            by_agent["default_executor"],
            {
                "agent": "default_executor",
                "quantity": 2,
                "rollouts": 2,
                "cached_input_tokens": 70,
                "input_tokens": 100,
                "output_tokens": 20,
            },
        )
        self.assertEqual(by_agent["main agent"]["rollouts"], 2)
        self.assertEqual(by_agent["main agent"]["input_tokens"], 300)
        self.assertEqual(by_agent["main agent"]["cached_input_tokens"], 210)
        self.assertEqual(by_agent["main agent"]["output_tokens"], 50)
        self.assertTrue(report["warnings"])
        self.assertNotIn("guardian", by_agent)

        markdown = self.run_report("--format", "markdown")
        self.assertEqual(markdown.returncode, 0, markdown.stderr)
        lines = markdown.stdout.splitlines()
        self.assertEqual(
            lines[0],
            "| Agent | Quantity | Rollouts | Cached input | Input | Output |",
        )
        self.assertTrue(all(line.count("|") == 7 for line in lines))

    def test_missing_marker_fails_without_guessing(self) -> None:
        self.build_fixture()
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--deployment-id",
                "different_task",
                "--sessions-root",
                str(self.sessions.parents[2]),
                "--caller-session-id",
                self.closure_id,
                "--end-time",
                "2026-08-23T10:06:00Z",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("was not found", completed.stderr)
        self.assertEqual(completed.stdout, "")

    def test_closure_profile_preserves_table_and_never_overwrites(self) -> None:
        self.build_fixture()
        output = Path(self.temporary.name) / "profile.json"
        standard = self.run_report()
        profiled = self.run_report("--profile-output", str(output))
        self.assertEqual(profiled.returncode, 0, profiled.stderr)
        self.assertEqual(profiled.stdout, standard.stdout)
        profile = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(profile["deployment_id"], "major_task")
        self.assertIn("wait_union_seconds", profile["totals"])
        self.assertNotIn("deployment request", output.read_text(encoding="utf-8"))
        original = output.read_bytes()
        refused = self.run_report("--profile-output", str(output))
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(output.read_bytes(), original)

    def test_table_and_closure_profile_share_own_usage_not_raw_history(self) -> None:
        parent = usage("2026-08-23T10:00:25Z", 100, 60, 20)
        self.write_session(self.root_id, [
            metadata(self.root_id, "2026-08-23T09:00:00Z"),
            user_message("2026-08-23T10:00:00Z", "private-message"),
            assistant_message("2026-08-23T10:00:20Z", "codex-workflow-deployment-start: major_task"),
            parent,
        ])
        for task, own in (("first", 20), ("second", 30)):
            self.write_session(task, [
                metadata(task, "2026-08-23T10:01:00Z", parent=self.root_id, task=task, role="worker"),
                parent,
                usage("2026-08-23T10:02:00Z", own, own // 2, own // 10),
            ])
        self.write_session(self.closure_id, [
            metadata(self.closure_id, "2026-08-23T10:03:00Z", parent=self.root_id, role="archivist"),
        ])
        output = Path(self.temporary.name) / "profile.json"
        standard = self.run_report()
        closure = self.run_report("--profile-output", str(output))
        as_json = self.run_report("--format", "json")
        diagnostic = self.run_report("--profile", "--format", "json")
        for run in (standard, closure, as_json, diagnostic):
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertNotIn("private-message", run.stdout + run.stderr)
        self.assertEqual(standard.stdout, closure.stdout)
        self.assertEqual(standard.stdout.splitlines(), [
            "| Agent | Quantity | Rollouts | Cached input | Input | Output |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
            "| worker | 2 | 2 | 25 | 50 | 5 |",
            "| archivist | 1 | 0 | 0 | 0 | 0 |",
            "| main agent | 1 | 1 | 60 | 100 | 20 |",
        ])
        profile = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(profile, json.loads(diagnostic.stdout))
        self.assertIn("not billed", profile["measurement_scope"])
        totals = profile["totals"]
        self.assertEqual(totals["raw_input_tokens"], 350)
        self.assertEqual(totals["inherited_input_tokens"], 200)
        self.assertEqual(totals["own_input_tokens"], 150)
        rows = json.loads(as_json.stdout)["rows"]
        for column, metric in (("rollouts", "usage_records"), ("cached_input_tokens", "cached_input_tokens"),
                               ("input_tokens", "input_tokens"), ("output_tokens", "output_tokens")):
            self.assertEqual(sum(row[column] for row in rows), totals["own_" + metric])

    def test_partial_tail_replay_is_excluded_but_idless_lookalike_is_flagged(self) -> None:
        for identified in (True, False):
            with self.subTest(identified=identified):
                tail = usage("2026-08-23T10:00:30Z", 100, 55, 10)
                if identified:
                    tail["event_id"] = "private-event-id"
                self.write_session(self.root_id, [
                    metadata(self.root_id, "2026-08-23T09:00:00Z"),
                    user_message("2026-08-23T10:00:00Z", "request"),
                    assistant_message("2026-08-23T10:00:20Z", "codex-workflow-deployment-start: major_task"),
                    usage("2026-08-23T10:00:25Z", 40, 20, 1),
                    tail,
                ])
                self.write_session(self.closure_id, [
                    metadata(self.closure_id, "2026-08-23T10:01:00Z", parent=self.root_id, role="archivist"),
                    {**tail, "timestamp": "2026-08-23T10:01:10Z"},
                    usage("2026-08-23T10:01:15Z", 20, 5, 1),
                ])
                output = Path(self.temporary.name) / f"profile-{identified}.json"
                run = self.run_report("--profile-output", str(output), "--format", "json")
                self.assertEqual(run.returncode, 0, run.stderr)
                profile_text = output.read_text(encoding="utf-8")
                self.assertNotIn("private-event-id", profile_text + run.stdout + run.stderr)
                totals = json.loads(profile_text)["totals"]
                result = json.loads(run.stdout)
                self.assertEqual(totals["raw_input_tokens"], 260)
                self.assertEqual(totals["own_input_tokens"], 160 if identified else 260)
                self.assertEqual(sum(row["input_tokens"] for row in result["rows"]), totals["own_input_tokens"])
                self.assertEqual(any("replay is ambiguous" in w for w in result["warnings"]), not identified)
                standard = self.run_report()
                self.assertEqual(standard.returncode, 0, standard.stderr)
                self.assertIn("| archivist | 1 | 1 | 5 | 20 | 1 |" if identified
                              else "| archivist | 1 | 2 | 60 | 120 | 11 |", standard.stdout)
                self.assertEqual("replay is ambiguous" in standard.stderr, not identified)

    def test_profile_requires_new_path_outside_repository(self) -> None:
        self.build_fixture()
        for path in (ROOT / "profile-must-not-exist.json", Path("relative.json"),
                     Path(self.temporary.name) / "missing" / "profile.json"):
            with self.subTest(path=path):
                result = self.run_report("--profile-output", str(path))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(path.exists())
        combined = self.run_report("--profile", "--profile-output", str(Path(self.temporary.name) / "combined.json"))
        self.assertEqual(combined.returncode, 2)

    def test_conflicting_ids_and_separate_calls_survive_all_table_modes(self) -> None:
        first = {**usage("2026-08-23T10:01:00Z", 50, 20, 2), "record_id": "private-first"}
        self.write_session(self.root_id, [
            metadata(self.root_id, "2026-08-23T09:00:00Z"),
            user_message("2026-08-23T10:00:00Z", "request"),
            assistant_message("2026-08-23T10:00:20Z", "codex-workflow-deployment-start: major_task"),
            first,
            {**first, "record_id": "private-second"},
            {**first, "timestamp": "2026-08-23T10:02:00Z"},
            {**usage("2026-08-23T10:03:00Z", 51, 20, 2), "record_id": "private-first"},
            {"timestamp": "2026-08-23T10:04:00Z", "type": "compacted", "payload": {"text": "private-summary"}},
        ])
        self.write_session(self.closure_id, [
            metadata(self.closure_id, "2026-08-23T10:05:00Z", parent=self.root_id, role="archivist"),
        ])
        output = Path(self.temporary.name) / "profile.json"
        plain = self.run_report("--format", "json")
        closure = self.run_report("--format", "json", "--profile-output", str(output))
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(closure.returncode, 0, closure.stderr)
        self.assertEqual(plain.stdout, closure.stdout)
        contents = output.read_text(encoding="utf-8")
        self.assertNotIn("private-", contents + plain.stdout + closure.stdout + plain.stderr + closure.stderr)
        report = json.loads(plain.stdout)
        self.assertEqual(report["rows"][-1]["input_tokens"], 151)
        self.assertEqual(report["rows"][-1]["rollouts"], 3)
        self.assertTrue(any("ambiguous repeats" in w for w in report["warnings"]))
        self.assertFalse(any("compaction" in w for w in report["warnings"]))
        profile = json.loads(contents)
        self.assertEqual(profile["agents"][0]["repeated_token_deliveries"], 1)
        self.assertTrue(any("compaction" in w for w in profile["warnings"]))

    def test_malformed_timestamp_does_not_echo_journal_text(self) -> None:
        self.build_fixture()
        self.write_session(self.root_id, [
            metadata(self.root_id, "2026-08-23T09:00:00Z"),
            user_message("2026-08-23T10:00:00Z", "request"),
            assistant_message("2026-08-23T10:00:20Z", "codex-workflow-deployment-start: major_task"),
            usage("private-invalid-timestamp", 50, 20, 2),
        ])
        completed = self.run_report()
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(completed.stdout, "")
        self.assertIn("timestamp", completed.stderr)
        self.assertNotIn("private-invalid-timestamp", completed.stderr)

    def test_invalid_deployment_id_reports_constraint(self) -> None:
        for invalid_id in (
            "<deployment_id>",
            "<!-- codex-workflow-deployment-start: major_task -->",
            "Major-Task",
            "a" * 65,
        ):
            with self.subTest(deployment_id=invalid_id):
                completed = subprocess.run(
                    [sys.executable, "-B", str(SCRIPT), "--deployment-id", invalid_id],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(completed.returncode, 2)
                self.assertIn(repr(invalid_id), completed.stderr)
                self.assertIn("[a-z0-9][a-z0-9_-]{0,63}", completed.stderr)
                self.assertEqual(completed.stdout, "")

    def test_repeated_marker_in_main_rollout_is_not_ambiguous(self) -> None:
        self.build_fixture()
        path = self.sessions / "rollout-2026-08-23T10-00-00-root-session.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    assistant_message(
                        "2026-08-23T10:00:32Z",
                        "Confirmed `codex-workflow-deployment-start: major_task`.",
                    )
                )
                + "\n"
            )
        completed = self.run_report("--format", "json")
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_marker_does_not_match_a_longer_deployment_id(self) -> None:
        self.build_fixture()
        path = self.sessions / "rollout-2026-08-23T10-00-00-root-session.jsonl"
        text = path.read_text(encoding="utf-8").replace(
            "codex-workflow-deployment-start: major_task",
            "codex-workflow-deployment-start: major_task_extra",
        )
        path.write_text(text, encoding="utf-8")
        completed = self.run_report()
        self.assertEqual(completed.returncode, 2)
        self.assertIn("was not found", completed.stderr)

    def test_hyphenated_deployment_id_matches_exact_marker(self) -> None:
        self.build_fixture()
        deployment_id = "2026-09-18-unified-chat"
        path = self.sessions / "rollout-2026-08-23T10-00-00-root-session.jsonl"
        text = path.read_text(encoding="utf-8").replace(
            "codex-workflow-deployment-start: major_task",
            f"codex-workflow-deployment-start: {deployment_id}",
        )
        path.write_text(text, encoding="utf-8")

        completed = self.run_report("--format", "json", deployment_id=deployment_id)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["deployment_id"], deployment_id)

        path.write_text(text.replace(deployment_id, deployment_id + "-extra"), encoding="utf-8")
        longer_marker = self.run_report(deployment_id=deployment_id)
        self.assertEqual(longer_marker.returncode, 2)
        self.assertIn("was not found", longer_marker.stderr)

    def test_marker_in_child_only_is_not_a_boundary(self) -> None:
        self.build_fixture()
        root = self.sessions / "rollout-2026-08-23T10-00-00-root-session.jsonl"
        root.write_text(
            root.read_text(encoding="utf-8").replace(
                "codex-workflow-deployment-start: major_task",
                "removed-deployment-boundary",
            ),
            encoding="utf-8",
        )
        explorer = self.sessions / (
            "rollout-2026-08-23T10-00-00-explorer-session.jsonl"
        )
        explorer.write_text(
            explorer.read_text(encoding="utf-8").replace(
                "Project context is ready.",
                "codex-workflow-deployment-start: major_task",
            ),
            encoding="utf-8",
        )

        completed = self.run_report()
        self.assertEqual(completed.returncode, 2)
        self.assertIn("main-agent rollout", completed.stderr)

    def test_non_archivist_child_cannot_run_the_closure_owned_report(self) -> None:
        self.build_fixture()
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--deployment-id",
                "major_task",
                "--sessions-root",
                str(self.sessions.parents[2]),
                "--caller-session-id",
                self.explorer_id,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("not a spawned Archivist", completed.stderr)

    def test_direct_root_mode_supports_deterministic_diagnostics(self) -> None:
        self.build_fixture()
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--deployment-id",
                "major_task",
                "--sessions-root",
                str(self.sessions.parents[2]),
                "--root-session-id",
                self.root_id,
                "--start-time",
                "2026-08-23T10:00:00Z",
                "--end-time",
                "2026-08-23T10:06:00Z",
                "--format",
                "json",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["root_session_id"], self.root_id)


if __name__ == "__main__":
    unittest.main()
