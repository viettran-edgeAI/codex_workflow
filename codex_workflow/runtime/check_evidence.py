"""Record portable, input-bound results for checks run in a Git worktree."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import time
import uuid


SCHEMA_VERSION = 1
UNSTABLE_EXIT_CODE = 3
GATE_BLOCKED_EXIT_CODE = 4
CHECK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}\Z")
VERSION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")
SENSITIVE_NAME = re.compile(
    r"(?:token|secret|password|passwd|credential|api[_-]?key|private[_-]?key|"
    r"access[_-]?key|cookie|authorization|bearer)",
    re.IGNORECASE,
)
SENSITIVE_ARGUMENT = re.compile(
    r"(?i)(--?[A-Za-z0-9_.-]*(?:token|secret|password|passwd|credential|"
    r"api[_-]?key|private[_-]?key|access[_-]?key|cookie|authorization|auth)"
    r"[A-Za-z0-9_.-]*)([=:]).*"
)
URL_CREDENTIALS = re.compile(r"(?i)(://)[^/@:\s]+:[^/@\s]+@")
AUTH_VALUE = re.compile(
    r"(?i)((?:authorization\s*[:=]\s*)?(?:bearer|basic)\s+)([^\s,;]+)"
)
SENSITIVE_INLINE = re.compile(
    r"(?i)([A-Za-z0-9_.-]*(?:token|secret|password|passwd|credential|"
    r"api[_-]?key|private[_-]?key|access[_-]?key|cookie|authorization|auth)"
    r"[A-Za-z0-9_.-]*\s*[:=]\s*)([^\s,;]+)"
)


class EvidenceError(ValueError):
    """Raised when an evidence record cannot be captured or compared safely."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


def _json_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _digest(value: object) -> str:
    return hashlib.sha256(_json_bytes(value)).hexdigest()


def _worktree_digest(root: Path) -> str:
    # Resolve aliases and normalize Windows casing without recording the path.
    return hashlib.sha256(os.fsencode(os.path.normcase(str(root.resolve())))).hexdigest()


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _git(root: Path, *arguments: str) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except subprocess.CalledProcessError as error:
        detail = os.fsdecode(error.stderr or b"").strip().splitlines()
        if detail:
            raise EvidenceError(
                f"Git input state could not be read: {detail[0][:200]}"
            ) from error
        raise EvidenceError("Git input state could not be read") from error
    except (OSError, subprocess.SubprocessError) as error:
        raise EvidenceError("Git input state could not be read") from error
    return result.stdout


def _git_root(root: Path) -> Path:
    if not root.is_dir():
        raise EvidenceError("project root is not a directory")
    try:
        actual = Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").strip()))
        revision = _git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
    except UnicodeError as error:
        raise EvidenceError("Git returned an invalid project identity") from error
    if actual.resolve() != root.resolve():
        raise EvidenceError("project root must be the Git worktree root")
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", revision):
        raise EvidenceError("Git returned an invalid revision")
    return actual.resolve()


def _within(path: Path, parent: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def _excluded(path: Path, exclusions: list[Path]) -> bool:
    return any(_within(path, excluded) for excluded in exclusions)


def _label(path: Path, root: Path) -> str:
    resolved = path.resolve(strict=False)
    try:
        return resolved.relative_to(root).as_posix() or "."
    except ValueError:
        return str(resolved)


def _is_reparse_point(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def _entry(path: Path, label: str) -> tuple[dict[str, object], dict[str, object]]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        missing = {"path": label, "kind": "missing"}
        return missing, {"path": label, "mtime_ns": None}
    except OSError as error:
        raise EvidenceError("an input could not be inspected") from error

    mode = stat.S_IMODE(info.st_mode)
    observed = {"path": label, "mtime_ns": info.st_mtime_ns}
    if stat.S_ISLNK(info.st_mode) or _is_reparse_point(info):
        try:
            target = os.fsencode(os.readlink(path))
        except OSError as error:
            raise EvidenceError("an input link could not be inspected") from error
        semantic = {
            "path": label,
            "kind": "link",
            "target_sha256": hashlib.sha256(target).hexdigest(),
            "mode": mode,
        }
        return semantic, observed
    if stat.S_ISDIR(info.st_mode):
        return {"path": label, "kind": "directory", "mode": mode}, observed
    if stat.S_ISREG(info.st_mode):
        try:
            file_hash = _file_digest(path)
        except OSError as error:
            raise EvidenceError("an input file could not be read") from error
        semantic = {
            "path": label,
            "kind": "file",
            "sha256": file_hash,
            "size": info.st_size,
            "mode": mode,
        }
        observed["size"] = info.st_size
        return semantic, observed
    semantic = {
        "path": label,
        "kind": "other",
        "mode": mode,
        "size": info.st_size,
    }
    return semantic, observed


def _scan_path(
    path: Path, label: str, exclusions: list[Path]
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    semantic: list[dict[str, object]] = []
    observed: list[dict[str, object]] = []

    def add(current: Path, current_label: str) -> dict[str, object]:
        current_semantic, current_observed = _entry(current, current_label)
        semantic.append(current_semantic)
        observed.append(current_observed)
        return current_semantic

    if _excluded(path, exclusions):
        return semantic, observed
    root_entry = add(path, label)
    if root_entry["kind"] != "directory":
        return semantic, observed

    def walk_error(_error: OSError) -> None:
        raise EvidenceError("an input directory could not be inspected")

    for current, directories, filenames in os.walk(
        path, topdown=True, followlinks=False, onerror=walk_error
    ):
        current_path = Path(current)
        directories.sort()
        filenames.sort()
        kept_directories: list[str] = []
        for name in directories:
            child = current_path / name
            child_label = f"{label}/{child.relative_to(path).as_posix()}"
            if name == ".git" or _excluded(child, exclusions):
                continue
            entry = add(child, child_label)
            if entry["kind"] == "directory":
                kept_directories.append(name)
        directories[:] = kept_directories
        for name in filenames:
            child = current_path / name
            if name == ".git" or _excluded(child, exclusions):
                continue
            add(child, f"{label}/{child.relative_to(path).as_posix()}")
    semantic.sort(key=lambda entry: str(entry["path"]))
    observed.sort(key=lambda entry: str(entry["path"]))
    return semantic, observed


def _parse_status(root: Path) -> list[tuple[str, str]]:
    raw = _git(
        root,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--no-renames",
        "-z",
    )
    changes: list[tuple[str, str]] = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        if len(item) < 4 or item[2:3] != b" ":
            raise EvidenceError("Git returned an invalid worktree status")
        status = item[:2].decode("ascii", errors="strict")
        changes.append((os.fsdecode(item[3:]), status))
    return changes


def _validate_output_paths(
    root: Path, evidence_dir: Path, log_paths: list[Path]
) -> None:
    root = _git_root(root)
    if evidence_dir == root or _within(root, evidence_dir):
        raise EvidenceError("the evidence directory cannot contain the worktree")
    if any(
        log_path == root or (log_path.exists() and log_path.is_dir())
        for log_path in log_paths
    ):
        raise EvidenceError("the log path must be a file outside the Git metadata")
    try:
        git_dir = Path(
            os.fsdecode(_git(root, "rev-parse", "--absolute-git-dir").strip())
        ).resolve()
        tracked = _git(root, "ls-files", "-z")
    except (OSError, UnicodeError) as error:
        raise EvidenceError("Git output paths could not be validated") from error
    outputs = [evidence_dir, *log_paths]
    if any(_within(output, git_dir) for output in outputs):
        raise EvidenceError("evidence and log files cannot be stored in Git metadata")
    for raw_path in tracked.split(b"\0"):
        if not raw_path:
            continue
        source = (root / os.fsdecode(raw_path)).resolve(strict=False)
        if _within(source, evidence_dir) or _within(evidence_dir, source):
            raise EvidenceError("the evidence directory overlaps a tracked input")
        if any(
            _within(source, log_path) or _within(log_path, source)
            for log_path in log_paths
        ):
            raise EvidenceError("the log path overlaps a tracked input")


def _parse_versions(values: list[str], field: str) -> list[dict[str, str]]:
    parsed: dict[str, str] = {}
    for value in values:
        name, separator, version = value.partition("=")
        if (
            not separator
            or not VERSION_NAME.fullmatch(name)
            or not version
            or any(ord(char) < 32 for char in version)
            or SENSITIVE_NAME.search(name)
        ):
            raise EvidenceError(f"invalid {field}; use NAME=VERSION without secrets")
        if name in parsed:
            raise EvidenceError(f"duplicate {field} name: {name}")
        parsed[name] = version
    return [{"name": name, "version": parsed[name]} for name in sorted(parsed)]


def _parse_environment_names(
    names: list[str], *, sensitive: bool
) -> list[str]:
    unique = sorted(set(names))
    for name in unique:
        if not VERSION_NAME.fullmatch(name):
            raise EvidenceError("invalid environment variable name")
        if not sensitive and SENSITIVE_NAME.search(name):
            raise EvidenceError(
                "secret-bearing environment names cannot be fingerprinted; "
                "use --sensitive-env to disable reuse"
            )
    return unique


def _safe_command(command: list[str]) -> tuple[list[str], bool]:
    safe: list[str] = []
    redacted = False
    redact_next = False
    for argument in command:
        if redact_next:
            safe.append("<redacted>")
            redacted = True
            redact_next = False
            continue
        match = SENSITIVE_ARGUMENT.search(argument)
        if match:
            safe.append(f"{match.group(1)}{match.group(2)}<redacted>")
            redacted = True
            continue
        sanitized = URL_CREDENTIALS.sub(r"\1<redacted>@", argument)
        sanitized = AUTH_VALUE.sub(r"\1<redacted>", sanitized)
        sanitized = SENSITIVE_INLINE.sub(r"\1<redacted>", sanitized)
        if sanitized != argument:
            redacted = True
        if (
            sanitized == argument
            and SENSITIVE_NAME.search(argument.lstrip("-"))
            and argument.startswith("-")
            and "=" not in argument
            and ":" not in argument
        ):
            safe.append(argument)
            redact_next = True
            continue
        safe.append(sanitized)
    return safe, redacted


def _snapshot(
    root: Path,
    command: list[str],
    input_paths: list[Path],
    tool_versions: list[dict[str, str]],
    dependencies: list[dict[str, str]],
    environment_names: list[str],
    sensitive_environment_names: list[str],
    inputs_complete: bool,
    exclusions: list[Path],
    cleanup_attempt: dict[str, str] | None = None,
) -> dict[str, object]:
    root = _git_root(root)
    safe_command, command_redacted = _safe_command(command)
    changes: list[dict[str, object]] = []
    change_observations: list[dict[str, object]] = []
    for relative, status in _parse_status(root):
        path = root / relative
        if _excluded(path, exclusions):
            continue
        files, observations = _scan_path(path, relative.replace("\\", "/"), exclusions)
        changes.append({"path": relative.replace("\\", "/"), "status": status, "files": files})
        change_observations.extend(observations)

    explicit_inputs: list[dict[str, object]] = []
    explicit_observations: list[dict[str, object]] = []
    normalized_inputs = sorted(
        {path.expanduser().resolve(strict=False) for path in input_paths},
        key=lambda path: str(path).casefold(),
    )
    for path in normalized_inputs:
        if _excluded(path, exclusions):
            raise EvidenceError("an explicit input is also an output path")
        label = _label(path, root)
        files, observations = _scan_path(path, label, exclusions)
        explicit_inputs.append({"path": label, "files": files})
        explicit_observations.extend(observations)

    declared_environment = {
        name: (
            hashlib.sha256(os.environ[name].encode("utf-8", errors="surrogatepass")).hexdigest()
            if name in os.environ
            else None
        )
        for name in environment_names
    }
    search_path = os.environ.get("PATH", "")
    path_extensions = os.environ.get("PATHEXT", "")
    sensitive_environment = {
        name: ("present" if name in os.environ else "unset")
        for name in sensitive_environment_names
    }
    try:
        revision = _git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
    except UnicodeError as error:
        raise EvidenceError("Git returned an invalid revision") from error
    environment = {
        "os": platform.system(),
        "os_release": platform.release(),
        "architecture": platform.machine(),
        "python_implementation": platform.python_implementation(),
        "python_version": platform.python_version(),
        "git_version": os.fsdecode(_git(root, "--version")).strip(),
        "path_sha256": hashlib.sha256(
            search_path.encode("utf-8", errors="surrogatepass")
        ).hexdigest(),
        "pathext_sha256": hashlib.sha256(
            path_extensions.encode("utf-8", errors="surrogatepass")
        ).hexdigest(),
        "declared": declared_environment,
        "sensitive_presence_only": sensitive_environment,
    }
    inputs = {
        "worktree_sha256": _worktree_digest(root),
        "revision": revision,
        "changed_files": changes,
        "explicit_inputs": explicit_inputs,
        "environment": environment,
        "tool_versions": tool_versions,
        "dependency_versions": dependencies,
        "command": safe_command,
    }
    if cleanup_attempt is not None:
        inputs["cleanup_for"] = cleanup_attempt
    observations = change_observations + explicit_observations
    return {
        "inputs": inputs,
        "input_fingerprint": _digest(inputs),
        "observation_fingerprint": _digest(observations),
        "coverage_complete": (
            inputs_complete
            and not command_redacted
            and not sensitive_environment_names
        ),
        "command_redacted": command_redacted,
    }


def _display_path(path: Path, root: Path) -> str:
    resolved = path.resolve(strict=False)
    try:
        return resolved.relative_to(root.resolve(strict=False)).as_posix()
    except ValueError:
        return str(resolved)


def _record_files(
    directory: Path, check: str
) -> list[tuple[str, Path, dict[str, object]]]:
    records: list[tuple[str, Path, dict[str, object]]] = []
    if not directory.is_dir():
        return records
    for path in directory.glob("*.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise EvidenceError("an evidence record is unreadable") from error
        if (
            not isinstance(value, dict)
            or value.get("schema_version") != SCHEMA_VERSION
            or not isinstance(value.get("check"), str)
        ):
            raise EvidenceError("an evidence record has an unsupported schema")
        if value["check"] == check:
            records.append((str(value.get("finished_at", "")), path, value))
    return sorted(records, key=lambda item: (item[0], item[1].name))


def attempt_reference(path: Path, record: dict[str, object]) -> dict[str, str]:
    # A real run writes a unique file even when inputs match. Reuse writes none.
    return {"check": str(record["check"]), "record": path.name, "sha256": _digest(record)}


def _cleanup_attempt(
    root: Path, directory: Path, check: str, target: str | None,
) -> dict[str, str] | None:
    if target is None:
        return None
    if not isinstance(target, str) or not CHECK_NAME.fullmatch(target) or target == check:
        raise EvidenceError("--cleanup-for must identify a different check")
    records = _record_files(directory, target)
    if not records:
        raise EvidenceError("cleanup requires an existing test attempt")
    _, path, record = records[-1]
    inputs = record.get("inputs")
    if not isinstance(inputs, dict) or inputs.get("worktree_sha256") != _worktree_digest(root):
        raise EvidenceError("cleanup target belongs to another or unknown worktree")
    return attempt_reference(path, record)


def _line_count(path: Path) -> int:
    count = 0
    last_byte = b""
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            count += block.count(b"\n")
            last_byte = block[-1:]
    if last_byte and last_byte != b"\n":
        count += 1
    return count


def _write_record(directory: Path, record: dict[str, object]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(record["check"]))[:80]
    target = directory / f"{safe_name}-{stamp}-{uuid.uuid4().hex[:8]}.json"
    temporary = directory / f".{target.name}.tmp"
    data = json.dumps(record, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except OSError as error:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise EvidenceError("the evidence record could not be written") from error
    return target


def run_check(
    args: argparse.Namespace, *, retry_fingerprint: str | None = None,
) -> tuple[dict[str, object], Path, int]:
    root = args.root.expanduser().resolve(strict=False)
    root = _git_root(root)
    if not CHECK_NAME.fullmatch(args.check):
        raise EvidenceError("check name must be a short non-sensitive identifier")
    command, command_redacted = _safe_command(args.command)
    if not args.command:
        raise EvidenceError("a command is required after --")
    blocked_exit_code = getattr(args, "blocked_exit_code", None)
    if blocked_exit_code is not None and not 1 <= blocked_exit_code <= 255:
        raise EvidenceError("blocked exit code must be between 1 and 255")
    tool_versions = _parse_versions(args.tool_version, "tool version")
    if not tool_versions:
        raise EvidenceError("at least one --tool-version is required")
    dependencies = _parse_versions(args.dependency, "dependency version")
    environment_names = _parse_environment_names(args.env, sensitive=False)
    sensitive_environment_names = _parse_environment_names(
        args.sensitive_env, sensitive=True
    )
    evidence_dir = args.evidence_dir.expanduser().resolve(strict=False)
    log_path = args.log.expanduser().resolve(strict=False) if args.log else None
    _validate_output_paths(
        root, evidence_dir, [log_path] if log_path is not None else []
    )
    exclusions = [evidence_dir]
    if log_path is not None:
        exclusions.append(log_path)
    if args.input:
        input_paths = [path.expanduser().resolve(strict=False) for path in args.input]
    else:
        input_paths = []
    cleanup_for = getattr(args, "cleanup_for", None)
    attempt = _cleanup_attempt(root, evidence_dir, args.check, cleanup_for)
    try:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.touch(exist_ok=True)
    except OSError as error:
        raise EvidenceError("an output directory could not be prepared") from error
    start_clock = time.perf_counter()
    before = _snapshot(
        root,
        args.command,
        input_paths,
        tool_versions,
        dependencies,
        environment_names,
        sensitive_environment_names,
        args.inputs_complete,
        exclusions,
        attempt,
    )
    if retry_fingerprint is not None and before["input_fingerprint"] != retry_fingerprint:
        raise EvidenceError("cleanup inputs changed before retry; review before an explicit run")
    started_at = _utc_now()
    check_start_clock = time.perf_counter()
    record: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "check": args.check,
        "started_at": started_at,
        "revision": before["inputs"]["revision"],  # type: ignore[index]
        "inputs": before["inputs"],
        "input_fingerprint": before["input_fingerprint"],
        "command_redacted": command_redacted,
        "command": command,
        "blocked_exit_code": blocked_exit_code,
    }
    try:
        if log_path is not None:
            with log_path.open("wb") as stream:
                completed = subprocess.run(
                    args.command,
                    cwd=root,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
        else:
            completed = subprocess.run(args.command, cwd=root, check=False)
    except OSError as error:
        # No process exit code exists. Supersede any old success, without
        # serializing raw exception text (it may contain command arguments).
        record.update(
            finished_at=_utc_now(),
            duration_ms=round((time.perf_counter() - check_start_clock) * 1000),
            input_fingerprint_after=None,
            stable_during_run=False,
            coverage_complete=False,
            exit_code=None,
            outcome="start_failed",
            start_error=type(error).__name__,
            reusable=False,
            log={"path": _display_path(log_path, root)} if log_path else None,
        )
        message = f"the check command could not be started ({type(error).__name__})"
        try:
            _write_record(evidence_dir, record)
        except (OSError, EvidenceError):
            message += "; attempt could not be recorded, do not trust prior evidence"
        raise EvidenceError(message) from error
    finished_at = _utc_now()
    duration_ms = round((time.perf_counter() - check_start_clock) * 1000)
    after = _snapshot(
        root,
        args.command,
        input_paths,
        tool_versions,
        dependencies,
        environment_names,
        sensitive_environment_names,
        args.inputs_complete,
        exclusions,
        _cleanup_attempt(root, evidence_dir, args.check, cleanup_for),
    )
    evidence_capture_duration_ms = max(
        0, round((time.perf_counter() - start_clock) * 1000) - duration_ms
    )
    stable = (
        before["input_fingerprint"] == after["input_fingerprint"]
        and before["observation_fingerprint"] == after["observation_fingerprint"]
    )
    coverage_complete = bool(before["coverage_complete"]) and bool(
        after["coverage_complete"]
    )
    outcome = (
        "unstable"
        if not stable
        else "passed"
        if completed.returncode == 0
        else "blocked"
        if blocked_exit_code is not None
        and completed.returncode == blocked_exit_code
        else "failed"
    )
    log_info: dict[str, object] | None = None
    if log_path is not None:
        try:
            log_bytes = log_path.stat().st_size
            line_count = _line_count(log_path)
        except OSError:
            log_bytes = None
            line_count = None
        log_info = {
            "path": _display_path(log_path, root),
            "bytes": log_bytes,
            "lines": line_count,
        }
    record.update(
        finished_at=finished_at,
        duration_ms=duration_ms,
        evidence_capture_duration_ms=evidence_capture_duration_ms,
        input_fingerprint_after=after["input_fingerprint"],
        stable_during_run=stable,
        coverage_complete=coverage_complete,
        exit_code=completed.returncode,
        outcome=outcome,
        reusable=stable and coverage_complete,
        log=log_info,
    )
    record_path = _write_record(evidence_dir, record)
    wrapper_exit = completed.returncode
    if not stable and wrapper_exit == 0:
        wrapper_exit = UNSTABLE_EXIT_CODE
    return record, record_path, wrapper_exit


def inspect_check(args: argparse.Namespace) -> dict[str, object]:
    root = _git_root(args.root.expanduser().resolve(strict=False))
    evidence_dir = args.evidence_dir.expanduser().resolve(strict=False)
    if not CHECK_NAME.fullmatch(args.check):
        raise EvidenceError("check name must be a short non-sensitive identifier")
    command, command_redacted = _safe_command(args.command)
    if not args.command:
        raise EvidenceError("a command is required after --")
    blocked_exit_code = getattr(args, "blocked_exit_code", None)
    if blocked_exit_code is not None and not 1 <= blocked_exit_code <= 255:
        raise EvidenceError("blocked exit code must be between 1 and 255")
    tool_versions = _parse_versions(args.tool_version, "tool version")
    if not tool_versions:
        raise EvidenceError("at least one --tool-version is required")
    dependencies = _parse_versions(args.dependency, "dependency version")
    environment_names = _parse_environment_names(args.env, sensitive=False)
    sensitive_environment_names = _parse_environment_names(
        args.sensitive_env, sensitive=True
    )
    records = _record_files(evidence_dir, args.check)
    if not records:
        _validate_output_paths(
            root,
            evidence_dir,
            [args.log.expanduser().resolve(strict=False)] if args.log else [],
        )
        return {
            "decision": "run",
            "reason": "no prior evidence",
            "check": args.check,
        }
    _, latest_path, latest = records[-1]
    record_link = _display_path(latest_path, root)
    prior = {
        "path": record_link,
        "outcome": latest.get("outcome"),
        "exit_code": latest.get("exit_code"),
        "finished_at": latest.get("finished_at"),
        "duration_ms": latest.get("duration_ms"),
        "input_fingerprint": latest.get("input_fingerprint_after"),
        "log": latest.get("log"),
    }
    output_logs: list[Path] = []
    if args.log:
        output_logs.append(args.log.expanduser().resolve(strict=False))
    saved_log = latest.get("log")
    if isinstance(saved_log, dict) and isinstance(saved_log.get("path"), str):
        saved_path = Path(saved_log["path"])
        output_logs.append(
            saved_path.resolve(strict=False)
            if saved_path.is_absolute()
            else (root / saved_path).resolve(strict=False)
        )
    _validate_output_paths(root, evidence_dir, output_logs)
    if args.fresh_required:
        return {
            "decision": "run",
            "reason": "a fresh result is required",
            "check": args.check,
            "prior": prior,
        }
    if (
        latest.get("reusable") is not True
        or latest.get("stable_during_run") is not True
        or latest.get("coverage_complete") is not True
        or latest.get("command_redacted") is True
    ):
        return {
            "decision": "run",
            "reason": "the prior check could not be started"
            if latest.get("outcome") == "start_failed"
            else "prior inputs were incomplete or changed during the check",
            "check": args.check,
            "prior": prior,
        }
    if not args.inputs_complete or command_redacted or sensitive_environment_names:
        return {
            "decision": "run",
            "reason": "current dependency or environment coverage is incomplete",
            "check": args.check,
            "prior": prior,
        }
    exclusions = [evidence_dir]
    exclusions.extend(output_logs)
    input_paths = (
        [path.expanduser().resolve(strict=False) for path in args.input]
        if args.input
        else []
    )
    current = _snapshot(
        root,
        args.command,
        input_paths,
        tool_versions,
        dependencies,
        environment_names,
        sensitive_environment_names,
        args.inputs_complete,
        exclusions,
        _cleanup_attempt(root, evidence_dir, args.check, getattr(args, "cleanup_for", None)),
    )
    if args.check != latest.get("check"):
        reason = "check identity changed"
        decision = "run"
    elif command != latest.get("command"):
        reason = "command changed"
        decision = "run"
    elif blocked_exit_code != latest.get("blocked_exit_code"):
        reason = "blocked exit-code policy changed"
        decision = "run"
    elif current["input_fingerprint"] != latest.get("input_fingerprint_after"):
        reason = "code, dependency, tool, environment or cleanup attempt changed"
        decision = "run"
    elif latest.get("outcome") == "blocked":
        reason = "the prior check was blocked and must be retried"
        decision = "run"
    else:
        reason = "inputs match the recorded result"
        decision = "reuse"
    current_changes = current["inputs"]["changed_files"]  # type: ignore[index]
    changed_files = [
        {"path": change["path"], "status": change["status"]}
        for change in current_changes
    ]
    return {
        "decision": decision,
        "reason": reason,
        "check": args.check,
        "prior": prior,
        "input_fingerprint": current["input_fingerprint"],
        "recorded_input_fingerprint": latest.get("input_fingerprint_after"),
        "changed_file_count": len(changed_files),
        "changed_files": changed_files[:25],
        "changed_files_truncated": len(changed_files) > 25,
    }


def _record_current(
    root: Path, evidence_dir: Path, record: dict[str, object], required_cleanup: str | None = None,
) -> tuple[bool, str]:
    if (
        record.get("outcome") != "passed"
        or record.get("exit_code") != 0
        or record.get("reusable") is not True
        or record.get("stable_during_run") is not True
        or record.get("coverage_complete") is not True
        or record.get("command_redacted") is True
    ):
        outcome = record.get("outcome")
        return False, f"latest result is {outcome}"

    inputs = record.get("inputs")
    if not isinstance(inputs, dict):
        return False, "recorded input details are unavailable"
    binding = inputs.get("cleanup_for")
    if required_cleanup is not None and (
        not isinstance(binding, dict) or binding.get("check") != required_cleanup
    ):
        return False, "cleanup does not cover the required test check"
    if binding is not None:
        if not isinstance(binding, dict) or not isinstance(binding.get("check"), str):
            return False, "invalid cleanup binding"
        try:
            attempt = _cleanup_attempt(root, evidence_dir, str(record["check"]), binding["check"])
        except EvidenceError as error:
            return False, str(error)
        if attempt != binding:
            return False, "cleanup does not cover the latest test attempt"
    command = inputs.get("command")
    explicit_inputs = inputs.get("explicit_inputs")
    environment = inputs.get("environment")
    tool_versions = inputs.get("tool_versions")
    dependencies = inputs.get("dependency_versions")
    if (
        not isinstance(command, list)
        or not all(isinstance(item, str) for item in command)
        or not isinstance(explicit_inputs, list)
        or not isinstance(environment, dict)
        or not isinstance(tool_versions, list)
        or not isinstance(dependencies, list)
    ):
        return False, "recorded input details are incomplete"
    if not all(
        isinstance(entry, dict)
        and isinstance(entry.get("name"), str)
        and isinstance(entry.get("version"), str)
        for entry in [*tool_versions, *dependencies]
    ):
        return False, "recorded tool or dependency versions are invalid"
    declared = environment.get("declared")
    sensitive = environment.get("sensitive_presence_only")
    if (
        not isinstance(declared, dict)
        or not all(isinstance(name, str) for name in declared)
        or not isinstance(sensitive, dict)
        or not all(isinstance(name, str) for name in sensitive)
    ):
        return False, "recorded environment details are invalid"
    input_paths: list[Path] = []
    for entry in explicit_inputs:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            return False, "recorded external input paths are invalid"
        path = Path(entry["path"])
        input_paths.append(path if path.is_absolute() else root / path)

    log_path: Path | None = None
    log = record.get("log")
    if isinstance(log, dict) and isinstance(log.get("path"), str):
        saved_path = Path(log["path"])
        log_path = saved_path if saved_path.is_absolute() else root / saved_path
    outputs = [log_path] if log_path is not None else []
    _validate_output_paths(root, evidence_dir, outputs)
    current = _snapshot(
        root,
        command,
        input_paths,
        [dict(entry) for entry in tool_versions],
        [dict(entry) for entry in dependencies],
        list(declared),
        list(sensitive),
        True,
        [evidence_dir, *outputs],
        binding,
    )
    if current["input_fingerprint"] != record.get("input_fingerprint_after"):
        return False, "code, dependency, tool, or environment inputs changed"
    return True, "inputs match the recorded result"


def ensure_check(
    args: argparse.Namespace, *, retry_cleanup: bool = False
) -> tuple[dict[str, object], int]:
    """Reuse a matching result or explicitly run the supplied check."""
    inspection = inspect_check(args)
    prior = inspection.get("prior")
    if retry_cleanup:
        if (
            args.blocked_exit_code is None
            or not isinstance(prior, dict)
            or prior.get("outcome") != "blocked"
        ):
            raise EvidenceError(
                "retry-cleanup requires a prior blocked result and --blocked-exit-code"
            )
        directory = args.evidence_dir.expanduser().resolve(strict=False)
        records = _record_files(directory, args.check)
        latest = records[-1][2]
        inputs = latest.get("inputs")
        root = args.root.expanduser().resolve(strict=False)
        if not isinstance(inputs, dict) or inputs.get("worktree_sha256") != _worktree_digest(root):
            raise EvidenceError("blocked cleanup belongs to another or unknown worktree")
        command, redacted = _safe_command(args.command)
        if (
            redacted
            or latest.get("command") != command
            or latest.get("blocked_exit_code") != args.blocked_exit_code
        ):
            raise EvidenceError(
                "cleanup command or blocked exit-code policy differs from the blocked result"
            )
        if (
            latest.get("stable_during_run") is not True
            or latest.get("coverage_complete") is not True
            or not inspection.get("input_fingerprint")
            or inspection["input_fingerprint"] != latest.get("input_fingerprint_after")
        ):
            raise EvidenceError("cleanup inputs changed or were incomplete; review before an explicit run")
    elif isinstance(prior, dict) and prior.get("outcome") == "blocked":
        return {
            "decision": "blocked", "check": args.check, "prior": prior,
            "reason": "use retry-cleanup to retry the blocked check",
        }, GATE_BLOCKED_EXIT_CODE

    if not retry_cleanup and inspection["decision"] == "reuse":
        assert isinstance(prior, dict)
        return {
            "decision": "reused", "check": args.check, "prior": prior,
            "outcome": prior["outcome"],
        }, int(prior["exit_code"])

    # Keep prior diagnostics intact when a check is run again.
    if args.log is None or args.log.exists():
        args.log = args.evidence_dir / f"{args.check.replace(':', '_')}-{uuid.uuid4().hex}.log"
    record, path, status = run_check(
        args, retry_fingerprint=str(inspection["input_fingerprint"]) if retry_cleanup else None,
    )
    if status == 0 and not record["reusable"]:
        status = GATE_BLOCKED_EXIT_CODE
    return {
        "decision": "ran", "check": args.check, "outcome": record["outcome"],
        "exit_code": record["exit_code"], "reusable": record["reusable"],
        "duration_ms": record["duration_ms"], "log": record["log"],
        "record": _display_path(path, args.root.expanduser().resolve(strict=False)),
    }, status


def gate_check(args: argparse.Namespace) -> tuple[dict[str, object], int]:
    root = _git_root(args.root.expanduser().resolve(strict=False))
    evidence_dir = args.evidence_dir.expanduser().resolve(strict=False)
    if not args.checks or len(set(args.checks)) != len(args.checks):
        raise EvidenceError("at least one unique required check is needed")
    required: dict[str, str] = {}
    for pair in getattr(args, "require_cleanup", []):
        cleanup, _, target = pair.partition("=")
        if (
            cleanup not in args.checks or target not in args.checks
            or cleanup == target or cleanup in required
        ):
            raise EvidenceError(
                "--require-cleanup needs CLEANUP=TEST with two distinct required checks"
            )
        required[cleanup] = target

    results: list[dict[str, object]] = []
    for check in args.checks:
        if not CHECK_NAME.fullmatch(check):
            raise EvidenceError("check name must be a short non-sensitive identifier")
        records = _record_files(evidence_dir, check)
        if not records:
            results.append(
                {"check": check, "status": "missing", "reason": "no evidence"}
            )
            continue
        _finished_at, path, record = records[-1]
        current, reason = _record_current(root, evidence_dir, record, required.get(check))
        outcome = record.get("outcome")
        status = (
            "passed"
            if current
            else outcome
            if outcome in {"blocked", "failed", "unstable", "start_failed"}
            else "stale"
        )
        results.append(
            {
                "check": check,
                "status": status,
                "reason": reason,
                "record": _display_path(path, root),
                "exit_code": record.get("exit_code"),
                "log": record.get("log"),
            }
        )
    complete = all(result["status"] == "passed" for result in results)
    return (
        {
            "status": "complete" if complete else "blocked",
            "checks": results,
        },
        0 if complete else GATE_BLOCKED_EXIT_CODE,
    )


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--check", required=True)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--input", type=Path, action="append", default=[])
    parser.add_argument("--tool-version", action="append", default=[])
    parser.add_argument("--dependency", action="append", default=[])
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--sensitive-env", action="append", default=[])
    parser.add_argument("--blocked-exit-code", type=int)
    parser.add_argument("--cleanup-for", metavar="TEST", help="bind cleanup to the latest TEST attempt")
    parser.add_argument(
        "--inputs-complete",
        action="store_true",
        help="assert that all external inputs are represented by versions or --input",
    )
    parser.add_argument("--log", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    run_parser = actions.add_parser("run", help="run a check and record its inputs")
    _add_common_arguments(run_parser)
    inspect_parser = actions.add_parser(
        "inspect", help="decide whether the latest result still matches current inputs"
    )
    _add_common_arguments(inspect_parser)
    inspect_parser.add_argument("--fresh-required", action="store_true")
    for action in ("ensure", "retry-cleanup"):
        action_parser = actions.add_parser(
            action, help="reuse or run a check" if action == "ensure" else "retry a blocked cleanup"
        )
        _add_common_arguments(action_parser)
        action_parser.add_argument("--fresh-required", action="store_true")
    gate_parser = actions.add_parser(
        "gate", help="block acceptance until required checks have current passing evidence"
    )
    gate_parser.add_argument("--evidence-dir", type=Path, required=True)
    gate_parser.add_argument("--root", type=Path, default=Path.cwd())
    gate_parser.add_argument("--check", dest="checks", action="append", required=True)
    gate_parser.add_argument(
        "--require-cleanup", metavar="CLEANUP=TEST", action="append", default=[],
        help="require CLEANUP to cover the latest TEST attempt (both --check IDs)",
    )
    args = parser.parse_args(argv)
    if getattr(args, "command", None) and args.command[0] == "--":
        args.command = args.command[1:]
    try:
        if args.action in {"ensure", "retry-cleanup"}:
            result, status = ensure_check(args, retry_cleanup=args.action == "retry-cleanup")
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return status
        if args.action == "run":
            record, path, status = run_check(args)
            root = args.root.expanduser().resolve(strict=False)
            print(
                json.dumps(
                    {
                        "decision": "ran",
                        "check": record["check"],
                        "outcome": record["outcome"],
                        "exit_code": record["exit_code"],
                        "stable_during_run": record["stable_during_run"],
                        "reusable": record["reusable"],
                        "duration_ms": record["duration_ms"],
                        "record": _display_path(path, root),
                        "input_fingerprint": record["input_fingerprint"],
                        "log": record["log"],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return status
        if args.action == "gate":
            result, status = gate_check(args)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return status
        result = inspect_check(args)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (EvidenceError, OSError, ValueError) as error:
        print(
            json.dumps(
                {"error": str(error), "decision": "run"},
                ensure_ascii=False,
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
