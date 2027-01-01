"""Cross-platform acceptance tests for the shipped preflight CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "codex_workflow" / "runtime" / "test_preflight.py"
sys.path.insert(0, str(SCRIPT.parent))
from test_preflight import platform_id


class PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def cli(self, *args, env=None):
        p = subprocess.run([sys.executable, "-B", str(SCRIPT), *args],
                           cwd=self.root, env=env, capture_output=True, text=True,
                           timeout=15, check=False)
        return p.returncode, json.loads(p.stdout) if p.stdout.strip() else None

    def test_platform_mapping(self):
        for args, host in [(("Linux", "5.15.0-generic"), "linux"),
                           (("Linux", "6.6.1-microsoft-standard-WSL2"), "wsl"),
                           (("Linux", "4.4.0-Microsoft"), "wsl"),
                           (("Windows", "11"), "windows"), (("Darwin", "24"), "macos")]:
            with self.subTest(host=host):
                self.assertEqual(platform_id(*args), host)

    def test_requires_an_explicit_scope(self):
        self.assertEqual(self.cli(), (2, None))

    def test_missing_tool_and_distribution_are_reported_together(self):
        code, report = self.cli("--tool", "codex-test-no-such-bin-2048",
                                "--dist", "codex-test-no-such-dist-2048")
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(len(report["checks"]), 2)
        self.assertTrue(all(not row["available"] and row["next"] for row in report["checks"]))

    def test_no_import_or_project_execution(self):
        # Synthetic package whose import would create a file. Only dist-info
        # metadata is permitted. Also create an inert "tool" that would fail if run.
        dist = self.root / "example_fixture-1.0.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: example-fixture\nVersion: 1.0\n")
        (self.root / "example_fixture.py").write_text(
            "from pathlib import Path\nPath('was-imported').touch()\nraise Exception()\n")
        name = "fixture-tool" + (".exe" if os.name == "nt" else "")
        tool = self.root / name
        tool.write_bytes(b"not runnable")
        tool.chmod(0o755)
        env = dict(os.environ, PATH=str(self.root), PYTHONPATH=str(self.root))
        args = ("--dist", "example-fixture", "--tool", name, "--tool", name)
        first = self.cli(*args, env=env)
        self.assertEqual(first, self.cli(*args, env=env))
        code, report = first
        self.assertEqual(code, 0)
        self.assertEqual(len(report["checks"]), 2)
        self.assertEqual(report["checks"][1]["version"], "1.0")
        self.assertFalse((self.root / "was-imported").exists())

    def test_explicit_binary_separate_from_package(self):
        code, report = self.cli("--executable", sys.executable, "--executable", "missing-browser")
        self.assertEqual(code, 1)
        states = {c["name"]: c["available"] for c in report["checks"]}
        self.assertTrue(states[sys.executable])
        self.assertFalse(states["missing-browser"])
        self.assertEqual(report["interpreter"], sys.executable)
        self.assertEqual(Path(report["cwd"]).resolve(), self.root.resolve())

    def test_wrong_platform_is_actionable(self):
        expected = "linux" if sys.platform == "win32" else "windows"
        code, report = self.cli("--expect-platform", expected)
        self.assertEqual(code, 1)
        self.assertEqual(report["checks"][0]["kind"], "platform")
        self.assertIn("environment", report["checks"][0]["next"])

    def test_tool_is_not_a_command_line(self):
        self.assertEqual(self.cli("--tool", "node --version"), (2, None))


if __name__ == "__main__":
    unittest.main()
