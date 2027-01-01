"""Read a compact, local task snapshot without changing the checkout."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _git(path: Path, *args: str) -> str:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX"):
        env.pop(key, None)
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
         "-C", str(path), *args],
        capture_output=True, check=True, timeout=20, env=env,
    )
    return os.fsdecode(result.stdout)


def _status(raw: str) -> dict[str, object]:
    branch = revision = upstream = ahead_behind = None
    counts = {"tracked": 0, "untracked": 0, "unmerged": 0}
    sample = []
    records = iter(raw.split("\0"))
    for entry in records:
        if not entry:
            continue
        if entry.startswith("# branch."):
            key, _, value = entry[2:].partition(" ")
            if key == "branch.head":
                branch = value
            elif key == "branch.oid":
                revision = None if value == "(initial)" else value
            elif key == "branch.upstream":
                upstream = value
            elif key == "branch.ab":
                ahead_behind = value
            continue
        kind = entry[0]
        if kind in ("1", "2", "u"):
            fields = entry.split(" ", {"1": 8, "2": 9, "u": 10}[kind])
            if len(fields) != {"1": 9, "2": 10, "u": 11}[kind]:
                raise ValueError("Invalid Git status record")
            status, path = fields[1], fields[-1]
            if kind == "2":
                next(records, None)  # Original path follows a rename record.
            category = "unmerged" if kind == "u" else "tracked"
        elif kind == "?":
            category, status, path = "untracked", "?", entry[2:]
        elif kind == "!":
            continue
        else:
            raise ValueError("Unknown Git status record")
        counts[category] += 1
        if len(sample) < 25:
            sample.append({"status": status, "path": path})
    return {
        "branch": branch, "revision": revision, "upstream": upstream,
        "ahead_behind_local": ahead_behind, "dirty": any(counts.values()),
        "changes": counts, "changed_files": sample,
        "changed_files_truncated": sum(counts.values()) > len(sample),
    }


def _read_checkout(project: Path) -> dict[str, object]:
    try:
        root = Path(_git(project, "rev-parse", "--show-toplevel").strip()).resolve()
        status = _status(_git(root, "status", "--porcelain=v2", "--branch", "-z",
                              "--untracked-files=normal"))
        git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir").strip())
        operations = [
            name for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                              "rebase-merge", "rebase-apply", "sequencer", "BISECT_LOG")
            if (git_dir / name).exists()
        ]
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"state": "unknown", "source": "git", "observed_at": _now(),
                "reason": "Git checkout state could not be read"}
    return {"state": "available", "source": "git", "observed_at": _now(),
            "root": str(root), **status, "operations_in_progress": operations}


def _read_checks(directory: Path, checkout: dict[str, object]) -> dict[str, object]:
    """Summarize recorded outcomes without claiming to validate their inputs."""
    if not directory.is_dir():
        return {"state": "unknown", "source": str(directory), "results": [],
                "reason": "Check evidence directory is missing"}
    latest: dict[str, tuple[str, Path, dict[str, object]]] = {}
    invalid = 0
    for path in sorted(directory.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            invalid += 1
            continue
        if (not isinstance(record, dict) or record.get("schema_version") != 1
                or not isinstance(record.get("check"), str)
                or not isinstance(record.get("finished_at"), str)):
            invalid += 1
            continue
        check = record["check"]
        candidate = (record["finished_at"], path, record)
        if check not in latest or candidate[:2] > latest[check][:2]:
            latest[check] = candidate
    results = []
    head = checkout.get("revision")
    for check, (finished_at, path, record) in sorted(latest.items()):
        revision = record.get("revision")
        matches = revision == head if isinstance(revision, str) and isinstance(head, str) else None
        freshness = (
            "stale" if matches is False else
            "revision_matches" if matches is True and checkout.get("dirty") is False
            and all(record.get(key) is True for key in
                    ("reusable", "stable_during_run", "coverage_complete")) else
            "unknown"
        )
        results.append({"check": check, "outcome": record.get("outcome", "unknown"),
                        "exit_code": record.get("exit_code"), "revision": revision,
                        "revision_matches_checkout": matches, "freshness": freshness,
                        "finished_at": finished_at, "record": str(path)})
    result = {"state": "available" if latest else "unknown", "source": str(directory),
              "results": results}
    if not latest:
        result["reason"] = "No valid check records were found"
    if invalid:
        result["invalid_records"] = invalid
    return result


def build_status(project: Path, *, evidence_dir: Path | None = None,
                 git_only: bool = False) -> dict[str, object]:
    checkout = _read_checkout(project.expanduser().resolve())
    result = {"generated_at": _now(), "read_only": True, "checkout": checkout}
    if not git_only:
        root = Path(str(checkout.get("root", project.expanduser().resolve())))
        directory = (evidence_dir or root / ".task" / "check-evidence").expanduser().resolve()
        result["checks"] = _read_checks(directory, checkout)
    return result


def register_parser(commands: argparse._SubParsersAction) -> None:
    cli = commands.add_parser("task-status", help="show a read-only local task snapshot")
    _add_options(cli)


def _add_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--evidence-dir", type=Path)
    parser.add_argument("--git-only", action="store_true", help="skip recorded check evidence")


def run(args: argparse.Namespace) -> int:
    print(json.dumps(build_status(args.project, evidence_dir=args.evidence_dir,
                                  git_only=args.git_only), sort_keys=True))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    _add_options(parser)
    raise SystemExit(run(parser.parse_args()))
