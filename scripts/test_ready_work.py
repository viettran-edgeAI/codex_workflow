"""Tests for deterministic readiness and handoff planning."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PACKAGE = Path(__file__).resolve().parents[1] / "codex_workflow"
sys.path.insert(0, str(PACKAGE))

from runtime.errors import WorkflowError
from runtime.ready_work import handoff_stats, select_ready, track_ready


class ReadyWorkTests(unittest.TestCase):
    def plan(self):
        return {
            "milestones": [
                {"id": "design", "producer": "E", "version": "v1"},
                {"id": "review", "producer": "R", "version": "v2"},
            ],
            "signals": [
                {"id": "design", "producer": "E", "version": "v1",
                 "state": "ready", "evidence": "design-ref"},
            ],
            "tasks": [
                {"id": "both", "requires": ["design", "review"], "eligible": True, "resources": []},
                {"id": "first", "requires": ["design"], "eligible": True, "resources": ["src"]},
                {"id": "second", "requires": ["design"], "eligible": True, "resources": ["src"]},
            ],
            "capacity": {"budget": 3, "charged": 0, "occupied": []},
            "claims": [],
        }

    def test_all_dependencies_and_resource_reservations(self):
        plan = self.plan()
        result = select_ready(plan)
        self.assertEqual(result["ready"], [{"task": "first", "inputs": {"design": "v1"}}])
        self.assertEqual([x["reason"] for x in result["deferred"]], ["dependency", "resource"])
        self.assertEqual(result["remaining_slots"], 2)
        plan["signals"].append({"id": "review", "producer": "R", "version": "v2",
                                "state": "ready", "evidence": "review-ref"})
        self.assertEqual([x["task"] for x in select_ready(plan)["ready"]], ["both", "first"])

    def test_signal_identity_and_progress(self):
        plan = self.plan()
        ready = plan["signals"][0]
        for change in ({"producer": "other"}, {"version": "old"}, {"state": "progress"}):
            with self.subTest(change=change):
                plan["signals"] = [dict(ready, **change)]
                self.assertEqual(select_ready(plan)["ready"], [])
        for state in ("blocked", "withdrawn"):
            with self.subTest(state=state):
                plan["signals"] = [ready, dict(ready, state=state), ready]
                self.assertEqual(select_ready(plan)["ready"], [])
        plan["signals"] = [ready, dict(ready, state="progress"), ready]
        self.assertEqual(len(select_ready(plan)["ready"]), 1)

    def test_claims_capacity_and_new_versions(self):
        plan = self.plan()
        plan["claims"] = [{"task": "first", "inputs": {"design": "v1"}, "state": "uncertain"}]
        result = select_ready(plan)
        self.assertEqual([x["reason"] for x in result["deferred"]],
                         ["dependency", "uncertain", "resource"])
        plan["claims"][0]["state"] = "completed"
        self.assertEqual([x["task"] for x in select_ready(plan)["ready"]], ["second"])
        plan["milestones"][0]["version"] = "v2"
        plan["signals"][0]["version"] = "v2"
        self.assertEqual(select_ready(plan)["ready"][0]["task"], "first")
        plan["capacity"]["charged"] = 3
        self.assertEqual(select_ready(plan)["remaining_slots"], 0)
        self.assertEqual(select_ready(plan)["ready"], [])

    def test_cli_and_invalid_json(self):
        command = [sys.executable, "-B", str(PACKAGE / "runtime" / "workflow.py"),
                   "ready-work", "--plan", "-", "--json"]
        plan = self.plan()
        result = subprocess.run(command, input=json.dumps(plan), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), select_ready(plan))
        invalid = subprocess.run(command, input='{"x":1,"x":2}', text=True, capture_output=True)
        self.assertNotEqual(invalid.returncode, 0)
        with self.assertRaises(WorkflowError):
            select_ready(dict(plan, capacity={"budget": True, "charged": 0, "occupied": []}))

    def tracked_plan(self):
        plan = self.plan()
        plan["queue_scope"] = "a" * 32
        plan["signals"][0]["next_tasks"] = ["first", "second"]
        return plan

    def test_tracked_signals_name_actual_consumers(self):
        plan = self.tracked_plan()
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            for targets in ([], ["unknown"], ["both", "unknown"]):
                with self.subTest(targets=targets):
                    plan["signals"][0]["next_tasks"] = targets
                    with self.assertRaises(WorkflowError):
                        track_ready(plan, state)
            self.assertFalse(state.exists())

    def test_tracked_handoffs_deduplicate_and_measure_only_acknowledged_starts(self):
        plan = self.tracked_plan()
        start = datetime(2027, 1, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            first = track_ready(plan, state, now=start)["ready"][0]
            again = track_ready(plan, state, now=start + timedelta(seconds=5))["ready"][0]
            self.assertEqual(first["run_id"], again["run_id"])
            plan["claims"] = [{"task": "first", "inputs": first["inputs"], "state": "claimed"}]
            plan["handoff_events"] = [
                {"type": "started", "run_id": first["run_id"], "native_start": True}
            ]
            track_ready(plan, state, now=start + timedelta(seconds=12))
            track_ready(plan, state, now=start + timedelta(seconds=20))
            with mock.patch("runtime.ready_work._utc", return_value=start + timedelta(seconds=20)):
                stats = handoff_stats(state)
            self.assertEqual(stats["count"], 1)
            self.assertEqual(stats["median_seconds"], 12)
            self.assertEqual(stats["p90_seconds"], 12)
            stored = state.read_text(encoding="utf-8")
            for value in ("design-ref", "first", "second", "a" * 32):
                self.assertNotIn(json.dumps(value), stored)

    def test_tracked_version_change_rejects_late_start(self):
        plan = self.tracked_plan()
        start = datetime(2027, 1, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            first = track_ready(plan, state, now=start)["ready"][0]
            plan["milestones"][0]["version"] = "v2"
            plan["signals"][0]["version"] = "v2"
            plan["claims"] = [{"task": "first", "inputs": first["inputs"], "state": "claimed"}]
            plan["handoff_events"] = [
                {"type": "started", "run_id": first["run_id"], "native_start": True}
            ]
            with self.assertRaises(WorkflowError):
                track_ready(plan, state, now=start + timedelta(seconds=1))
            self.assertEqual(handoff_stats(state)["count"], 0)

    def test_tracked_scope_and_native_acknowledgement(self):
        plan = self.tracked_plan()
        start = datetime(2027, 1, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            first = track_ready(plan, state, now=start)["ready"][0]
            other = dict(plan, queue_scope="b" * 32)
            second = track_ready(other, state, now=start)["ready"][0]
            self.assertNotEqual(first["run_id"], second["run_id"])
            plan["claims"] = [{"task": "first", "inputs": first["inputs"], "state": "uncertain"}]
            plan["handoff_events"] = [
                {"type": "started", "run_id": first["run_id"], "native_start": True}
            ]
            with self.assertRaises(WorkflowError):
                track_ready(plan, state, now=start)
            plan["claims"][0]["state"] = "claimed"
            plan["handoff_events"][0]["native_start"] = False
            with self.assertRaises(WorkflowError):
                track_ready(plan, state, now=start)

    def test_tracking_is_explicit_and_stats_are_read_only(self):
        plan = self.tracked_plan()
        command = [sys.executable, "-B", str(PACKAGE / "runtime" / "workflow.py")]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            result = subprocess.run(
                command + ["ready-work", "--plan", "-", "--state", str(state), "--json"],
                input=json.dumps(plan), text=True, capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(state.exists())
            result = subprocess.run(command + ["handoff-stats", "--state", str(state), "--json"],
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["count"], 0)
            self.assertFalse(state.exists())

    def test_concurrent_tracked_proposals_share_run_ids(self):
        plan = self.tracked_plan()
        start = datetime(2027, 1, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            with ThreadPoolExecutor(max_workers=4) as workers:
                results = list(workers.map(lambda _: track_ready(plan, state, now=start), range(8)))
            run_ids = {result["ready"][0]["run_id"] for result in results}
            self.assertEqual(len(run_ids), 1)
            self.assertEqual(handoff_stats(state)["count"], 0)

    def test_started_run_is_not_reoffered_when_claim_disappears(self):
        plan = self.tracked_plan()
        plan["capacity"] = {"budget": 1, "charged": 0, "occupied": []}
        start = datetime(2027, 1, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state.json"
            first = track_ready(plan, state, now=start)["ready"][0]
            plan["claims"] = [{"task": "first", "inputs": first["inputs"], "state": "claimed"}]
            plan["handoff_events"] = [
                {"type": "started", "run_id": first["run_id"], "native_start": True}
            ]
            track_ready(plan, state, now=start + timedelta(seconds=1))
            del plan["handoff_events"]
            for claim_state in ("claimed", "uncertain", "completed"):
                with self.subTest(claim_state=claim_state):
                    plan["claims"][0]["state"] = claim_state
                    result = track_ready(plan, state, now=start + timedelta(seconds=2))
                    self.assertEqual(result["deferred"][1]["reason"], claim_state)
            plan["claims"] = []
            result = track_ready(plan, state, now=start + timedelta(seconds=3))
            self.assertEqual([item["task"] for item in result["ready"]], ["second"])
            self.assertEqual(result["deferred"][1]["reason"], "started")
            self.assertEqual(result["remaining_slots"], 0)
            plan["milestones"][0]["version"] = "v2"
            plan["signals"][0]["version"] = "v2"
            plan["claims"] = [{"task": "first", "inputs": first["inputs"], "state": "claimed"}]
            result = track_ready(plan, state, now=start + timedelta(seconds=4))
            self.assertEqual(result["deferred"][1]["reason"], "claimed")
            plan["claims"] = []
            result = track_ready(plan, state, now=start + timedelta(seconds=4))
            self.assertEqual(result["ready"][0]["task"], "first")
            self.assertNotEqual(result["ready"][0]["run_id"], first["run_id"])
            self.assertEqual(handoff_stats(state)["count"], 1)

    def test_untracked_planning_remains_stateless(self):
        plan = self.plan()
        first = select_ready(plan)
        self.assertEqual(select_ready(plan), first)
        self.assertEqual(first["ready"][0]["task"], "first")


if __name__ == "__main__":
    unittest.main()
