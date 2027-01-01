"""Synthetic regression checks for scoped journal reporting."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] /
                       "codex_workflow/skills/deployment-token-report/scripts"))
import report_tokens as report


def event(kind, second, payload):
    return {"type": kind, "timestamp": f"2026-01-01T00:00:{second:02d}Z", "payload": payload}


def metadata(second=0, **changes):
    payload = dict(id="root", session_id="root", source="cli", thread_source="user",
                   originator="test", cwd="/synthetic", history_mode="default",
                   model_provider="openai", base_instructions=None,
                   timestamp=f"2026-01-01T00:00:{second:02d}Z")
    payload.update(changes)
    return event("session_meta", second, payload)


def write(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


class ProfilePortabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def split(self):
        first = [metadata(), event("event_msg", 1, {"type": "task_started", "turn_id": "one"}),
                 event("event_msg", 3, {"type": "turn_aborted", "turn_id": "one"})]
        second = [metadata(10), event("event_msg", 11, {"type": "task_started", "turn_id": "two"})]
        write(self.root / "first.jsonl", first)
        write(self.root / "second.jsonl", second)
        return second

    def test_scoped_split_requires_matching_identity_and_distinct_turns(self):
        second = self.split()
        write(self.root / "other1.jsonl", [metadata(id="other", session_id="other")])
        write(self.root / "other2.jsonl", [metadata(10, id="other", session_id="other")])
        index = report.build_index(self.root, [], root_id="root")
        self.assertEqual(len(index["root"].segments), 2)
        self.assertEqual(len(list(report.session_records(index["root"], []))), 5)
        for change in (lambda r: r[0]["payload"].update(cwd="/different"),
                       lambda r: r[1]["payload"].update(turn_id="one"),
                       lambda r: r[0]["payload"].update(timestamp="2026-01-01T00:00:02Z")):
            changed = json.loads(json.dumps(second))
            change(changed)
            write(self.root / "second.jsonl", changed)
            with self.assertRaises(report.ReportError):
                report.build_index(self.root, [], root_id="root")
        self.split()
        first = [metadata(), event("event_msg", 1, {"type": "task_started", "turn_id": "one"}),
                 event("event_msg", 3, {"type": "turn_aborted", "turn_id": "other"})]
        write(self.root / "first.jsonl", first)
        with self.assertRaises(report.ReportError):
            report.build_index(self.root, [], root_id="root")

    def test_split_child_has_distinct_shared_session_identity(self):
        source = {"subagent": {"thread_spawn": {
            "parent_thread_id": "root", "agent_role": "worker", "agent_path": "worker-path"}}}

        def child_meta(second):
            return metadata(second, id="worker", session_id="root", source=source,
                            thread_source="subagent")

        first = [child_meta(0), event("event_msg", 1, {"type": "task_started", "turn_id": "one"}),
                 event("event_msg", 3, {"type": "turn_aborted", "turn_id": "one"})]
        second = [child_meta(10), event("event_msg", 11, {"type": "task_started", "turn_id": "two"})]
        write(self.root / "first.jsonl", first)
        write(self.root / "second.jsonl", second)
        index = report.build_index(self.root, [], root_id="worker")
        self.assertEqual(len(index["worker"].segments), 2)

        for change in (lambda p: p.update(session_id="other"),
                       lambda p: p.update(session_id=""),
                       lambda p: p.update(parent_thread_id="other"),
                       lambda p: p["source"]["subagent"]["thread_spawn"].update(parent_thread_id="other"),
                       lambda p: p["source"]["subagent"]["thread_spawn"].update(agent_role="other"),
                       lambda p: p.update(source="cli")):
            changed = json.loads(json.dumps(second))
            change(changed[0]["payload"])
            write(self.root / "second.jsonl", changed)
            with self.assertRaises(report.ReportError):
                report.build_index(self.root, [], root_id="worker")

        first[0]["payload"]["parent_thread_id"] = "other"
        second[0]["payload"]["parent_thread_id"] = "other"
        write(self.root / "first.jsonl", first)
        write(self.root / "second.jsonl", second)
        with self.assertRaises(report.ReportError):
            report.build_index(self.root, [], root_id="worker")
        first[0]["payload"].pop("parent_thread_id")
        second[0]["payload"].pop("parent_thread_id")
        first[0]["payload"]["session_id"] = ""
        second[0]["payload"]["session_id"] = ""
        write(self.root / "first.jsonl", first)
        write(self.root / "second.jsonl", second)
        with self.assertRaises(report.ReportError):
            report.build_index(self.root, [], root_id="worker")

    def test_marker_and_windowed_metadata(self):
        marker = lambda text, second: event("response_item", second, {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})
        command = lambda second, kind, cid, **extra: event("event_msg", second, {
            "type": kind, "item": {"type": "CommandExecution", "id": cid, **extra}})
        spawn = lambda second, cid, mode: event("response_item", second, {
            "type": "function_call", "name": "spawn_agent", "call_id": cid,
            "arguments": json.dumps({"fork_turns": mode})})
        records = [metadata(), marker("codex-workflow-deployment-start: demoExtra", 1),
                   marker("<!-- codex-workflow-deployment-start: demo -->", 5),
                   spawn(4, "old", "all"), spawn(6, "a", "none"), spawn(7, "b", "all"),
                   spawn(21, "late", "all"), command(6, "item_started", "x"),
                   command(7, "item_started", "y"), command(9, "item_completed", "x"),
                   command(10, "item_completed", "y"), command(11, "item_completed", "z"),
                   command(12, "item_completed", "duration", duration={"secs": 1, "nanos": 0})]
        write(self.root / "root.jsonl", records)
        index = report.build_index(self.root, [], root_id="root")
        start = report.find_boundary(index["root"], "demo", [])
        self.assertEqual(start.second, 5)
        with self.assertRaises(report.ReportError):
            report.find_boundary(index["root"], "dem", [])
        end = report.parse_time("2026-01-01T00:00:20Z", field="test")
        metrics = report.profile_deployment(index["root"], index, start, end, [])["efficiency"]
        self.assertEqual(metrics["worker_fork_requests"], {"all": 1, "none": 1, "unknown": 0})
        self.assertEqual(metrics["command_duration_records"], 3)
        self.assertEqual(metrics["command_duration_unavailable"], 1)
        self.assertEqual(metrics["command_sum_seconds"], 7)
        self.assertEqual(metrics["command_union_seconds"], 5)


if __name__ == "__main__":
    unittest.main()
