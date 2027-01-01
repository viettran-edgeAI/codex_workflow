"""Focused tests for portable check-result evidence."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "codex_workflow"
sys.path.insert(0, str(PACKAGE))

from runtime import check_evidence as evidence


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        check=False,
        text=True,
    )
    if result.returncode:
        raise AssertionError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


class CheckEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.root = base / "project"
        self.root.mkdir()
        self.evidence_dir = self.root / ".task" / "check-evidence"
        self.log_path = self.root / ".task" / "logs" / "unit.log"
        self.outside = base / "external-input.txt"
        self.outside.write_text("external-v1\n", encoding="utf-8")
        (self.root / "source.txt").write_text("source-v1\n", encoding="utf-8")
        self.script = self.root / "check.py"
        self.script.write_text("print('check passed')\n", encoding="utf-8")
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "Evidence Test")
        git(self.root, "config", "user.email", "evidence-test@example.invalid")
        git(self.root, "add", "source.txt", "check.py")
        git(self.root, "commit", "-m", "baseline")
        self.command = [sys.executable, "-B", str(self.script)]

    def _args(
        self,
        *,
        command: list[str] | None = None,
        check: str = "unit",
        inputs: list[Path] | None = None,
        tool_versions: list[str] | None = None,
        dependencies: list[str] | None = None,
        env: list[str] | None = None,
        sensitive_env: list[str] | None = None,
        complete: bool = True,
        fresh: bool = False,
        blocked_exit_code: int | None = None,
        log_path: Path | None = None,
    ) -> argparse.Namespace:
        return argparse.Namespace(
            root=self.root,
            evidence_dir=self.evidence_dir,
            check=check,
            input=inputs or [],
            tool_version=tool_versions or [f"python={platform.python_version()}"],
            dependency=dependencies or [],
            env=env or [],
            sensitive_env=sensitive_env or [],
            inputs_complete=complete,
            log=log_path or self.log_path,
            command=command or self.command,
            fresh_required=fresh,
            blocked_exit_code=blocked_exit_code,
        )

    def _run(self, **kwargs):
        record, path, status = evidence.run_check(self._args(**kwargs))
        return record, path, status

    def _inspect(self, **kwargs):
        return evidence.inspect_check(self._args(**kwargs))

    def _cli(
        self,
        action: str,
        *,
        environment: dict[str, str] | None = None,
        tool_version: str = f"python={platform.python_version()}",
        dependency: str = "checker=1.0",
        fresh: bool = False,
        check: str = "environment",
        check_command: list[str] | None = None,
        blocked_exit_code: int | None = None,
        log_path: Path | None = None,
    ) -> tuple[dict[str, object], int]:
        command = [
            sys.executable,
            "-B",
            str(PACKAGE / "runtime" / "check_evidence.py"),
            action,
            "--evidence-dir",
            str(self.evidence_dir),
            "--check",
            check,
            "--root",
            str(self.root),
            "--inputs-complete",
            "--tool-version",
            tool_version,
            "--dependency",
            dependency,
            "--input",
            str(self.outside),
            "--env",
            "WF8_TEST_ENV",
        ]
        if action == "run":
            command.extend(["--log", str(log_path or self.log_path)])
        if blocked_exit_code is not None:
            command.extend(["--blocked-exit-code", str(blocked_exit_code)])
        if fresh:
            command.append("--fresh-required")
        command.extend(["--", *(check_command or self.command)])
        child_environment = os.environ.copy()
        child_environment.update(environment or {"WF8_TEST_ENV": "first"})
        completed = subprocess.run(
            command,
            cwd=self.root,
            env=child_environment,
            capture_output=True,
            check=False,
            text=True,
        )
        return json.loads(completed.stdout), completed.returncode

    def _gate_cli(self, *checks: str, require_cleanup=None) -> tuple[dict[str, object], int]:
        command = [
            sys.executable,
            "-B",
            str(PACKAGE / "runtime" / "check_evidence.py"),
            "gate",
            "--evidence-dir",
            str(self.evidence_dir),
            "--root",
            str(self.root),
        ]
        for check in checks:
            command.extend(["--check", check])
        if require_cleanup:
            command.extend(["--require-cleanup", require_cleanup])
        completed = subprocess.run(
            command,
            cwd=self.root,
            env={**os.environ, "WF8_TEST_ENV": "first"},
            capture_output=True,
            check=False,
            text=True,
        )
        return json.loads(completed.stdout or completed.stderr), completed.returncode

    def test_unchanged_inputs_reuse_result_and_expose_record_and_log(self) -> None:
        record, path, status = self._run()

        self.assertEqual(status, 0)
        self.assertEqual(record["outcome"], "passed")
        self.assertEqual(record["revision"], git(self.root, "rev-parse", "HEAD"))
        self.assertTrue(record["stable_during_run"])
        self.assertTrue(record["reusable"])
        self.assertEqual(record["log"]["lines"], 1)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["check"], "unit")

        result = self._inspect()
        self.assertEqual(result["decision"], "reuse")
        self.assertEqual(result["prior"]["path"], path.relative_to(self.root).as_posix())
        self.assertEqual(result["prior"]["outcome"], "passed")
        self.assertEqual(result["prior"]["log"]["path"], self.log_path.relative_to(self.root).as_posix())

    def test_changed_tracked_and_new_files_invalidate_the_result(self) -> None:
        self._run()

        (self.root / "source.txt").write_text("source-v2\n", encoding="utf-8")
        self.assertEqual(self._inspect()["decision"], "run")
        (self.root / "source.txt").write_text("source-v1\n", encoding="utf-8")
        self.assertEqual(self._inspect()["decision"], "reuse")

        (self.root / "new-input.txt").write_text("new\n", encoding="utf-8")
        result = self._inspect()
        self.assertEqual(result["decision"], "run")
        self.assertIn(
            "new-input.txt",
            [change["path"] for change in result["changed_files"]],
        )

    def test_external_input_tool_dependency_and_environment_changes_invalidate(self) -> None:
        record, status = self._cli("run")
        self.assertEqual(status, 0)
        self.assertEqual(record["outcome"], "passed")
        self.assertEqual(self._cli("inspect")[0]["decision"], "reuse")
        self.assertEqual(
            self._cli("inspect", tool_version="python=3.13.4")[0]["decision"],
            "run",
        )
        self.assertEqual(
            self._cli("inspect", dependency="checker=2.0")[0]["decision"],
            "run",
        )

        self.outside.write_text("external-v2\n", encoding="utf-8")
        self.assertEqual(self._cli("inspect")[0]["decision"], "run")
        self.assertEqual(
            self._cli(
                "inspect", environment={"WF8_TEST_ENV": "second"}
            )[0]["decision"],
            "run",
        )

    def test_input_change_during_run_marks_result_unstable(self) -> None:
        mutator = self.root / "mutate.py"
        mutator.write_text(
            "from pathlib import Path\n"
            "Path('source.txt').write_text('source-during-check\\\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        command = [sys.executable, "-B", str(mutator)]

        record, _path, status = self._run(command=command)

        self.assertEqual(status, evidence.UNSTABLE_EXIT_CODE)
        self.assertFalse(record["stable_during_run"])
        self.assertEqual(record["outcome"], "unstable")
        self.assertFalse(record["reusable"])
        self.assertEqual(self._inspect(command=command)["decision"], "run")

    def test_log_and_evidence_outputs_do_not_change_directory_input(self) -> None:
        record, _path, status = self._run(inputs=[self.root])

        self.assertEqual(status, 0)
        self.assertTrue(record["stable_during_run"])
        self.assertTrue(record["reusable"])

    def test_log_output_cannot_hide_a_tracked_input(self) -> None:
        args = self._args()
        args.log = self.root / "source.txt"

        with self.assertRaisesRegex(evidence.EvidenceError, "overlaps a tracked input"):
            evidence.run_check(args)

        self.assertEqual(
            (self.root / "source.txt").read_text(encoding="utf-8"), "source-v1\n"
        )

    def test_mandatory_fresh_check_always_requests_a_run(self) -> None:
        _record, status = self._cli("run")
        self.assertEqual(status, 0)

        result, status = self._cli("inspect", fresh=True)

        self.assertEqual(status, 0)
        self.assertEqual(result["decision"], "run")
        self.assertEqual(result["reason"], "a fresh result is required")
        self.assertTrue(result["prior"]["path"])

    def test_failure_result_is_reusable_as_diagnostic_evidence(self) -> None:
        failing = self.root / "fail.py"
        failing.write_text("raise SystemExit(7)\n", encoding="utf-8")
        command = [sys.executable, "-B", str(failing)]

        record, _path, status = self._run(command=command, check="failure")

        self.assertEqual(status, 7)
        self.assertEqual(record["outcome"], "failed")
        result = self._inspect(command=command, check="failure")
        self.assertEqual(result["decision"], "reuse")
        self.assertEqual(result["prior"]["exit_code"], 7)

    def test_blocked_cleanup_preserves_tests_and_blocks_acceptance_until_retry(self) -> None:
        test_log = self.evidence_dir / "logs" / "browser-tests.log"
        test_record, _path, test_status = self._run(
            check="browser-tests", log_path=test_log
        )
        self.assertEqual(test_status, 0)
        self.assertEqual(test_record["outcome"], "passed")

        cleanup_script = self.outside
        cleanup_script.write_text(
            "print('cleanup blocked: synthetic profile is busy')\n"
            "raise SystemExit(75)\n",
            encoding="utf-8",
        )
        cleanup_command = [sys.executable, "-B", str(cleanup_script)]
        cleanup_log = self.evidence_dir / "logs" / "browser-cleanup.log"
        cleanup_result, cleanup_status = self._cli(
            "run",
            check="browser-cleanup",
            check_command=cleanup_command,
            blocked_exit_code=75,
            log_path=cleanup_log,
        )
        cleanup_record = json.loads(
            (self.root / cleanup_result["record"]).read_text(encoding="utf-8")
        )

        self.assertEqual(cleanup_status, 75)
        self.assertEqual(cleanup_record["outcome"], "blocked")
        self.assertIn(
            "cleanup blocked: synthetic profile is busy",
            cleanup_log.read_text(encoding="utf-8"),
        )
        gate, gate_status = self._gate_cli("browser-tests", "browser-cleanup")
        self.assertEqual(gate_status, evidence.GATE_BLOCKED_EXIT_CODE)
        self.assertEqual(gate["status"], "blocked")
        self.assertEqual(
            [item["status"] for item in gate["checks"]], ["passed", "blocked"]
        )

        test_inspection = self._inspect(
            check="browser-tests", log_path=test_log
        )
        cleanup_inspection = evidence.inspect_check(
            self._args(
                check="browser-cleanup",
                command=cleanup_command,
                inputs=[cleanup_script],
                blocked_exit_code=75,
                log_path=cleanup_log,
            )
        )
        self.assertEqual(test_inspection["decision"], "reuse")
        self.assertEqual(cleanup_inspection["decision"], "run")
        self.assertEqual(cleanup_inspection["prior"]["outcome"], "blocked")

        cleanup_script.write_text(
            "print('cleanup complete')\n",
            encoding="utf-8",
        )
        self.assertEqual(
            evidence.inspect_check(
                self._args(
                    check="browser-cleanup",
                    command=cleanup_command,
                    inputs=[cleanup_script],
                    blocked_exit_code=75,
                    log_path=cleanup_log,
                )
            )["decision"],
            "run",
        )
        _cleanup_result, cleanup_status = self._cli(
            "run",
            check="browser-cleanup",
            check_command=cleanup_command,
            blocked_exit_code=75,
            log_path=cleanup_log,
        )
        self.assertEqual(cleanup_status, 0)
        gate, gate_status = self._gate_cli("browser-tests", "browser-cleanup")
        self.assertEqual(gate_status, 0)
        self.assertEqual(gate["status"], "complete")

    def test_gate_requires_current_passing_results(self) -> None:
        self._run(check="unit")
        gate, status = self._gate_cli("unit")
        self.assertEqual(status, 0)
        self.assertEqual(gate["status"], "complete")

        (self.root / "source.txt").write_text("source-changed\n", encoding="utf-8")
        gate, status = self._gate_cli("unit")
        self.assertEqual(status, evidence.GATE_BLOCKED_EXIT_CODE)
        self.assertEqual(gate["checks"][0]["status"], "stale")

    def _ensure_cli(self, action="ensure", *, check="unit", command=None, complete=True,
                    fresh=False, blocked=None, inputs=(), cleanup_for=None):
        args = [sys.executable, "-B", str(PACKAGE / "runtime" / "check_evidence.py"),
                action, "--root", str(self.root), "--evidence-dir", str(self.evidence_dir),
                "--check", check, "--tool-version", f"python={platform.python_version()}"]
        if complete:
            args.append("--inputs-complete")
        if fresh:
            args.append("--fresh-required")
        if blocked is not None:
            args.extend(["--blocked-exit-code", str(blocked)])
        if cleanup_for is not None:
            args.extend(["--cleanup-for", cleanup_for])
        for path in inputs:
            args.extend(["--input", str(path)])
        args.extend(["--", *(command or self.command)])
        result = subprocess.run(args, cwd=self.root, capture_output=True, text=True)
        return json.loads(result.stdout or result.stderr), result.returncode

    def test_failed_fresh_start_supersedes_success_even_after_launcher_returns(self) -> None:
        # Moving an external executable changes neither the argv nor the Git inputs.
        launcher = self.root.parent / "check-launcher.exe"
        if os.name == "nt":
            shutil.copyfile(os.environ["COMSPEC"], launcher)
            command = [str(launcher), "/d", "/c", "exit 0"]
        else:
            launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            launcher.chmod(0o700)
            command = [str(launcher)]
        first, status = self._ensure_cli(command=command)
        self.assertEqual(status, 0)
        missing = launcher.with_suffix(".offline")
        launcher.rename(missing)
        failed, status = self._ensure_cli(command=command, fresh=True)
        self.assertEqual(status, 2)
        self.assertIn("could not be started", failed["error"])
        missing.rename(launcher)
        gate, status = self._gate_cli("unit")
        self.assertEqual((gate["checks"][0]["status"], status), ("start_failed", 4))
        latest = self.root / gate["checks"][0]["record"]
        record = json.loads(latest.read_text(encoding="utf-8"))
        self.assertIsNone(record["exit_code"])
        self.assertFalse(record["reusable"])
        self.assertTrue((self.root / first["record"]).is_file())
        recovered, status = self._ensure_cli(command=command)
        self.assertEqual((recovered["decision"], status), ("ran", 0))
        self.assertEqual(self._gate_cli("unit")[1], 0)

    def test_bound_cleanup_tracks_actual_attempt_not_test_input_or_reuse(self) -> None:
        first, status = self._ensure_cli(check="tests")
        self.assertEqual(status, 0)
        cleanup, status = self._ensure_cli(check="tidy", cleanup_for="tests")
        self.assertEqual((cleanup["decision"], status), ("ran", 0))
        reused, status = self._ensure_cli(check="tests")
        self.assertEqual((reused["prior"]["path"], status), (first["record"], 0))
        self.assertEqual(self._ensure_cli(check="unrelated", fresh=True)[1], 0)
        self.assertEqual(self._ensure_cli(check="tidy", cleanup_for="tests")[0]["decision"], "reused")
        self.assertEqual(self._gate_cli("tests", "tidy", require_cleanup="tidy=tests")[1], 0)
        fresh, status = self._ensure_cli(check="tests", fresh=True)
        self.assertEqual((fresh["decision"], status), ("ran", 0))
        self.assertNotEqual(first["record"], fresh["record"])
        gate, status = self._gate_cli("tests", "tidy")
        self.assertEqual(status, 4)
        self.assertEqual([item["status"] for item in gate["checks"]], ["passed", "stale"])
        new_cleanup, status = self._ensure_cli(check="tidy", cleanup_for="tests")
        self.assertEqual((new_cleanup["decision"], status), ("ran", 0))
        self.assertNotEqual(cleanup["record"], new_cleanup["record"])
        self.assertEqual(self._gate_cli("tests", "tidy", require_cleanup="tidy=tests")[1], 0)

    def test_start_failure_without_log_preserves_error_and_redacts_command(self) -> None:
        command = [str(self.root.parent / "missing.exe"), "--api-token=secret-sentinel"]
        failed, status = self._ensure_cli("run", command=command)
        self.assertEqual(status, 2)
        self.assertIn("could not be started", failed["error"])
        record, = self.evidence_dir.glob("*.json")
        self.assertNotIn("secret-sentinel", record.read_text(encoding="utf-8"))
        with patch.object(evidence, "_write_record", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(evidence.EvidenceError, "could not be started.*not be recorded"):
                self._run(command=command)

    def test_explicit_gate_rejects_unbound_or_wrong_cleanup_only(self) -> None:
        self.assertEqual(self._ensure_cli(check="tidy", cleanup_for="tests")[1], 2)
        self.assertEqual(self._ensure_cli(check="tidy", cleanup_for="tidy")[1], 2)
        self.assertEqual(self._gate_cli("tidy", require_cleanup="tidy=tests")[1], 2)
        for check in ("tests", "other", "tidy"):
            self.assertEqual(self._ensure_cli(check=check)[1], 0)
        self.assertEqual(self._gate_cli("tests", "tidy")[1], 0)
        gate, status = self._gate_cli("tests", "tidy", require_cleanup="tidy=tests")
        self.assertEqual(status, 4)
        self.assertEqual([item["status"] for item in gate["checks"]], ["passed", "stale"])
        self.assertEqual(self._ensure_cli(check="tidy", cleanup_for="other")[1], 0)
        self.assertEqual(self._gate_cli("tests", "tidy", require_cleanup="tidy=tests")[1], 4)
        self.assertEqual(self._gate_cli("other", "tidy", require_cleanup="tidy=other")[1], 0)
        self.assertEqual(self._ensure_cli(check="tidy", cleanup_for="tests")[0]["decision"], "ran")
        self.assertEqual(self._gate_cli("tests", "tidy", require_cleanup="tidy=tests")[1], 0)

    def test_bound_retry_cannot_silently_switch_to_new_test_attempt(self) -> None:
        self.assertEqual(self._ensure_cli(check="tests")[1], 0)
        args = dict(check="tidy", command=[sys.executable, "-c", "raise SystemExit(75)"],
                    blocked=75, cleanup_for="tests")
        self.assertEqual(self._ensure_cli(**args)[1], 75)
        self.assertEqual(self._ensure_cli("retry-cleanup", **args)[1], 75)
        self.assertEqual(self._ensure_cli(check="tests", fresh=True)[1], 0)
        rejected, status = self._ensure_cli("retry-cleanup", **args)
        self.assertEqual(status, 2)
        self.assertIn("inputs changed", rejected["error"])

    def test_ensure_reuses_only_current_passing_evidence(self) -> None:
        first, status = self._ensure_cli()
        self.assertEqual((first["decision"], status), ("ran", 0))
        reused, status = self._ensure_cli()
        self.assertEqual((reused["decision"], status), ("reused", 0))
        self.assertEqual(reused["prior"]["path"], first["record"])
        fresh, status = self._ensure_cli(fresh=True)
        self.assertEqual((fresh["decision"], status), ("ran", 0))
        self.assertNotEqual(first["log"]["path"], fresh["log"]["path"])
        (self.root / "source.txt").write_text("changed\n", encoding="utf-8")
        changed, status = self._ensure_cli()
        self.assertEqual((changed["decision"], status), ("ran", 0))
        incomplete, status = self._ensure_cli(complete=False)
        self.assertEqual((incomplete["decision"], status), ("ran", 4))

    def test_retry_cleanup_does_not_repeat_tests_or_replace_diagnostics(self) -> None:
        tests, status = self._ensure_cli(check="tests")
        self.assertEqual(status, 0)
        cleanup = self.outside
        lock = cleanup.with_suffix(".lock")
        lock.write_text("busy", encoding="utf-8")
        cleanup.write_text(
            "from pathlib import Path\n"
            "raise SystemExit(75 if Path(__file__).with_suffix('.lock').exists() else 0)\n",
            encoding="utf-8",
        )
        command = [sys.executable, "-B", str(cleanup)]
        blocked, status = self._ensure_cli(check="cleanup", command=command, blocked=75, inputs=[cleanup])
        self.assertEqual((blocked["outcome"], status), ("blocked", 75))
        again, status = self._ensure_cli(check="cleanup", command=command, blocked=75, inputs=[cleanup])
        self.assertEqual((again["decision"], status), ("blocked", 4))
        rejected, status = self._ensure_cli("retry-cleanup", check="cleanup", blocked=75)
        self.assertEqual(status, 2)
        lock.unlink()
        retried, status = self._ensure_cli("retry-cleanup", check="cleanup", command=command, blocked=75, inputs=[cleanup])
        self.assertEqual((retried["outcome"], status), ("passed", 0))
        self.assertTrue((self.root / blocked["log"]["path"]).exists())
        current_tests, status = self._ensure_cli(check="tests")
        self.assertEqual((current_tests["decision"], status), ("reused", 0))
        rejected, status = self._ensure_cli("retry-cleanup", check="cleanup", command=command, blocked=75)
        self.assertEqual(status, 2)

    def test_retry_and_reuse_are_bound_to_originating_worktree(self) -> None:
        cleanup = self.root / "cleanup.py"
        cleanup.write_text("raise SystemExit(75)\n", encoding="utf-8")
        command = [sys.executable, "-B", "cleanup.py"]
        blocked, status = self._ensure_cli(check="cleanup", command=command, blocked=75)
        self.assertEqual(status, 75)
        other = self.root.parent / "other"
        git(self.root.parent, "clone", "-q", str(self.root), str(other))
        (other / "cleanup.py").write_text(cleanup.read_text(encoding="utf-8"), encoding="utf-8")
        args = [sys.executable, "-B", str(PACKAGE / "runtime" / "check_evidence.py"),
                "retry-cleanup", "--root", str(other), "--evidence-dir", str(self.evidence_dir),
                "--check", "cleanup", "--tool-version", f"python={platform.python_version()}",
                "--inputs-complete", "--blocked-exit-code", "75", "--", *command]
        result = subprocess.run(args, cwd=other, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("another or unknown worktree", result.stderr)
        unit_command = [sys.executable, "-B", "check.py"]
        unit, status = self._ensure_cli(command=unit_command)
        self.assertEqual(status, 0)
        other_args = self._args(command=unit_command)
        other_args.root = other
        self.assertEqual(evidence.inspect_check(other_args)["decision"], "run")
        gate, status = evidence.gate_check(argparse.Namespace(
            root=other, evidence_dir=self.evidence_dir, checks=["unit"]
        ))
        self.assertEqual((gate["checks"][0]["status"], status), ("stale", 4))
        retry, status = self._ensure_cli("retry-cleanup", check="cleanup", command=command, blocked=75)
        self.assertEqual((retry["outcome"], status), ("blocked", 75))
        cleanup.write_text("raise SystemExit(0)\n", encoding="utf-8")
        rejected, status = self._ensure_cli("retry-cleanup", check="cleanup", command=command, blocked=75)
        self.assertEqual(status, 2)
        self.assertIn("inputs changed", rejected["error"])
        record_path = self.root / retry["record"]
        legacy = json.loads(record_path.read_text(encoding="utf-8"))
        del legacy["inputs"]["worktree_sha256"]
        record_path.write_text(json.dumps(legacy), encoding="utf-8")
        rejected, status = self._ensure_cli("retry-cleanup", check="cleanup", command=command, blocked=75)
        self.assertEqual(status, 2)
        self.assertIn("unknown worktree", rejected["error"])

    def test_incomplete_or_redacted_inputs_never_allow_reuse(self) -> None:
        record, _path, _status = self._run(complete=False)
        self.assertFalse(record["reusable"])
        self.assertEqual(self._inspect(complete=False)["decision"], "run")

        for check, secret, suffix in (
            ("redacted-flag", "sentinel-secret-value", ["--api-token=sentinel-secret-value"]),
            (
                "redacted-header",
                "sentinel-header-value",
                ["--header", "Authorization: Bearer sentinel-header-value"],
            ),
        ):
            with self.subTest(check=check):
                command = [*self.command, *suffix]
                record, path, _status = self._run(command=command, check=check)
                serialized = path.read_text(encoding="utf-8")
                self.assertNotIn(secret, serialized)
                self.assertTrue(record["command_redacted"])
                self.assertFalse(record["reusable"])
                self.assertEqual(
                    self._inspect(command=command, check=check)["decision"], "run"
                )

    def test_sensitive_environment_is_not_saved_and_disables_reuse(self) -> None:
        secret = "environment-secret-value"
        args = [
            sys.executable,
            "-B",
            str(PACKAGE / "runtime" / "check_evidence.py"),
            "run",
            "--evidence-dir",
            str(self.evidence_dir),
            "--check",
            "secret-environment",
            "--root",
            str(self.root),
            "--tool-version",
            f"python={platform.python_version()}",
            "--sensitive-env",
            "WF8_SECRET_VALUE",
            "--log",
            str(self.log_path),
            "--inputs-complete",
            "--",
            *self.command,
        ]
        child_environment = os.environ.copy()
        child_environment["WF8_SECRET_VALUE"] = secret
        completed = subprocess.run(
            args,
            cwd=self.root,
            env=child_environment,
            capture_output=True,
            check=False,
            text=True,
        )
        self.assertEqual(completed.returncode, 0)
        result = json.loads(completed.stdout)
        path = self.root / result["record"]
        record = json.loads(path.read_text(encoding="utf-8"))
        serialized = path.read_text(encoding="utf-8")

        self.assertNotIn(secret, serialized)
        self.assertFalse(record["reusable"])
        self.assertEqual(result["reusable"], False)


if __name__ == "__main__":
    unittest.main()
