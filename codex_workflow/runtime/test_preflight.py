"""Report availability of an explicit test dependency set in this interpreter.

Read-only: no install, shell, subprocess, package import, network or cache.
A passing preflight is not a passing test.
"""
from __future__ import annotations

import argparse
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys


def platform_id(system: str, release: str) -> str:
    if system == "Linux" and ("microsoft" in release.lower() or "wsl" in release.lower()):
        return "wsl"
    return {"Windows": "windows", "Linux": "linux", "Darwin": "macos"}.get(system, "other")


def identifier(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]*", value):
        raise argparse.ArgumentTypeError("expected a single tool or distribution name")
    return value


def inspect(args: argparse.Namespace) -> dict:
    host = platform_id(platform.system(), platform.release())
    checks = []

    def result(kind, name, ok, *, hint=None, version=None):
        row = {"kind": kind, "name": name, "available": bool(ok)}
        if not ok:
            row["next"] = hint
        elif version is not None:
            row["version"] = version
        checks.append(row)

    if args.expect_platform:
        result("platform", args.expect_platform, host == args.expect_platform,
               hint="Run this probe in the same operating environment as the test.")
    for name in sorted(set(args.tool)):
        result("path-tool", name, shutil.which(name) is not None,
               hint="Check the PATH of the intended test environment, not another shell.")
    for name in sorted(set(args.dist)):
        try:
            version = metadata.version(name)
        except metadata.PackageNotFoundError:
            version = None
        result("python-distribution", name, bool(version), version=version,
               hint="Use the test suite's Python interpreter/venv and its locked dependencies.")
    for name in sorted(set(args.executable)):
        path = Path(name)
        executable = path.is_file() and os.access(path, os.X_OK)
        if os.name == "nt":
            # Windows access(X_OK) alone accepts any readable file. Never use a
            # shell or file association to validate a requested native binary.
            executable = executable and path.suffix.lower() in {".exe", ".com"}
        result("executable-file", name, executable,
               hint="Check the exact binary path used by the suite in this environment.")
    return {"schema": 1, "platform": host, "python": platform.python_version(),
            "interpreter": sys.executable, "cwd": str(Path.cwd()), "checks": checks,
            "status": "available" if all(row["available"] for row in checks) else "blocked"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-platform", choices=("windows", "linux", "wsl", "macos", "other"))
    parser.add_argument("--tool", type=identifier, action="append", default=[],
                        help="External command in this PATH, e.g. node (repeatable)")
    parser.add_argument("--dist", type=identifier, action="append", default=[],
                        help="Installed Python distribution in this interpreter (repeatable)")
    parser.add_argument("--executable", action="append", default=[], metavar="PATH",
                        help="Exact executable path required by the suite, e.g. a browser")
    args = parser.parse_args(argv)
    if not (args.expect_platform or args.tool or args.dist or args.executable):
        parser.error("declare at least one prerequisite from the actual test suite")
    try:
        report = inspect(args)
    except (OSError, ValueError):
        # A broken metadata store or inaccessible path must not look like a pass.
        print(json.dumps({"schema": 1, "status": "probe-error",
                          "next": "Check access to the local dependency metadata and paths."}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "available" else 1


if __name__ == "__main__":
    sys.exit(main())
