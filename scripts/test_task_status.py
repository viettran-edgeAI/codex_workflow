"""Offline tests for local task snapshots."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "codex_workflow"
sys.path.insert(0, str(PACKAGE))
sys.path.insert(0, str(ROOT / "scripts"))

from runtime import task_status
import package_release


class TaskStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "project"
        self.root.mkdir()
        self.git("init", "-q")
        (self.root / ".gitignore").write_text(".task/\n", encoding="utf-8")
        (self.root / "source.txt").write_text("one\n", encoding="utf-8")
        self.git("add", ".gitignore", "source.txt")
        self.commit("baseline")
        self.head = self.git("rev-parse", "HEAD")
        self.evidence = self.root / ".task" / "check-evidence"

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false",
             "-c", "core.hooksPath=" + str(Path(self.temporary.name) / "no-hooks"),
             "-c", "user.name=Snapshot Test", "-c", "user.email=snapshot@example.invalid",
             "-C", str(self.root), *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, message: str) -> None:
        self.git("commit", "-qm", message)

    def record(self, revision: str) -> None:
        self.evidence.mkdir(parents=True, exist_ok=True)
        (self.evidence / "unit.json").write_text(json.dumps({
            "schema_version": 1, "check": "unit", "finished_at": "2026-12-15T00:00:00Z",
            "revision": revision, "outcome": "passed", "exit_code": 0,
            "reusable": True, "stable_during_run": True, "coverage_complete": True,
        }), encoding="utf-8")

    def test_clean_dirty_and_missing_checkout(self) -> None:
        clean = task_status.build_status(self.root, git_only=True)
        self.assertTrue(clean["read_only"])
        self.assertNotIn("checks", clean)
        self.assertEqual(clean["checkout"]["revision"], self.head)
        self.assertFalse(clean["checkout"]["dirty"])
        (self.root / "source.txt").write_text("changed\n", encoding="utf-8")
        (self.root / "new.txt").write_text("new\n", encoding="utf-8")
        dirty = task_status.build_status(self.root, git_only=True)["checkout"]
        self.assertTrue(dirty["dirty"])
        self.assertEqual(dirty["changes"], {"tracked": 1, "untracked": 1, "unmerged": 0})
        missing = task_status.build_status(self.root / "missing", git_only=True)
        self.assertEqual(missing["checkout"]["state"], "unknown")

    def test_changed_inputs_and_revision_do_not_reuse_green_status(self) -> None:
        self.record(self.head)
        def result() -> dict:
            return task_status.build_status(self.root)["checks"]["results"][0]

        self.assertEqual(result()["freshness"], "revision_matches")
        (self.root / "source.txt").write_text("changed\n", encoding="utf-8")
        self.assertEqual(result()["freshness"], "unknown")
        self.git("add", "source.txt")
        self.commit("changed")
        self.assertEqual(result()["freshness"], "stale")
        self.assertEqual(result()["outcome"], "passed")

    def test_missing_and_invalid_records_do_not_hide_checkout(self) -> None:
        missing = task_status.build_status(self.root)
        self.assertEqual(missing["checks"]["state"], "unknown")
        self.record(self.head)
        (self.evidence / "bad.json").write_bytes(b"\xff")
        report = task_status.build_status(self.root)
        self.assertEqual(report["checkout"]["state"], "available")
        self.assertEqual(report["checks"]["invalid_records"], 1)
        self.assertEqual(report["checks"]["results"][0]["check"], "unit")

    def test_git_only_does_not_read_evidence(self) -> None:
        with patch.object(task_status, "_read_checks", side_effect=AssertionError):
            task_status.build_status(self.root, git_only=True)

    def test_rename_and_unmerged_status_are_counted(self) -> None:
        raw = ("# branch.oid abc\0# branch.head main\0"
               "2 R. N... 100644 100644 100644 a b R100 new name\0old name\0"
               "u UU N... 100644 100644 100644 100644 a b c conflict\0? extra\0")
        status = task_status._status(raw)
        self.assertEqual(status["changes"], {"tracked": 1, "untracked": 1, "unmerged": 1})
        self.assertEqual(status["changed_files"][0]["path"], "new name")

    def test_cli_and_release_members(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(PACKAGE / "runtime" / "workflow.py"),
             "task-status", "--project", str(self.root), "--git-only"],
            check=True, capture_output=True, text=True,
        )
        self.assertEqual(json.loads(result.stdout)["checkout"]["revision"], self.head)
        entries = [name.rstrip("/") for _, name, directory
                   in package_release._source_entries(PACKAGE) if not directory]
        package_release._verify_member_names(entries)
        entries.remove("codex_workflow/runtime/task_status.py")
        with self.assertRaisesRegex(package_release.ReleaseError, "archive is missing"):
            package_release._verify_member_names(entries)


if __name__ == "__main__":
    unittest.main()
