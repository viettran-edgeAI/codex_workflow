"""Advise on ready work and optionally record local handoff delays."""

from __future__ import annotations

import json
import hashlib
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import uuid

from runtime.errors import WorkflowError


STATE_SCHEMA = 1
MAX_STATE_BYTES = 512 * 1024
MAX_TRACKED_RECORDS = 512
MAX_HANDOFF_EVENTS = 1024
REASON_CODES = ("capacity", "resource", "approval", "ineligible", "other")
MAX_PENDING_AGE = timedelta(days=30)
MAX_TOMBSTONE_AGE = timedelta(days=90)
_HEX_32 = frozenset("0123456789abcdef")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ValueError("invalid JSON constant")


def read_plan(path: str) -> object:
    """Read UTF-8 JSON without including input contents in error messages."""
    try:
        data = sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()
        return json.loads(
            data.decode("utf-8-sig"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
    except (OSError, UnicodeError, ValueError):
        raise WorkflowError("cannot read valid UTF-8 JSON plan") from None


def _object(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or (
        value.keys() - set(required) - set(optional)
    ):
        raise WorkflowError("invalid plan object fields")
    return value


def _text(value):
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
        raise WorkflowError("invalid plan identifier or reference")
    return value


def _list(value):
    if not isinstance(value, list):
        raise WorkflowError("invalid plan list")
    return value


def _names(value):
    names = [_text(item) for item in _list(value)]
    if len(set(names)) != len(names):
        raise WorkflowError("duplicate plan identifier")
    return names


def _inputs(value):
    if not isinstance(value, dict):
        raise WorkflowError("invalid claim inputs")
    return {_text(key): _text(version) for key, version in value.items()}


def _count(value):
    if type(value) is not int or value < 0:
        raise WorkflowError("capacity counts must be nonnegative integers")
    return value


def _opaque_id(value):
    value = _text(value)
    if len(value) != 32 or any(character not in _HEX_32 for character in value):
        raise WorkflowError("invalid opaque queue or run ID")
    return value


def _evaluate(plan: object, *, tracked: bool, terminal_reasons=None) -> tuple[dict, dict]:
    """Evaluate the legacy proposal and return private tracked context."""
    optional = ("queue_scope", "handoff_events") if tracked else ()
    plan = _object(
        plan,
        ("milestones", "signals", "tasks", "capacity", "claims"),
        optional,
    )
    queue_scope = _opaque_id(plan.get("queue_scope")) if tracked else None

    milestones = {}
    for entry in _list(plan["milestones"]):
        entry = _object(entry, ("id", "producer", "version"))
        key, producer, version = (_text(entry[field]) for field in ("id", "producer", "version"))
        if key in milestones:
            raise WorkflowError("duplicate milestone ID")
        milestones[key] = (producer, version)

    tasks = []
    task_requirements = {}
    for entry in _list(plan["tasks"]):
        entry = _object(entry, ("id", "requires", "eligible", "resources"))
        task = _text(entry["id"])
        if task in task_requirements:
            raise WorkflowError("duplicate task ID")
        requires = _names(entry["requires"])
        if any(key not in milestones for key in requires):
            raise WorkflowError("task requires an unknown milestone")
        if type(entry["eligible"]) is not bool:
            raise WorkflowError("task eligibility must be explicit")
        task_requirements[task] = requires
        tasks.append((task, requires, entry["eligible"], set(_names(entry["resources"]))))

    signals = {}
    ready_for_tasks = {}
    for entry in _list(plan["signals"]):
        signal_optional = ("evidence", "next_tasks")
        entry = _object(entry, ("id", "producer", "version", "state"), signal_optional)
        key, producer, version, state = (
            _text(entry[field]) for field in ("id", "producer", "version", "state")
        )
        if state not in ("ready", "blocked", "withdrawn", "progress"):
            raise WorkflowError("invalid signal state")
        if state == "ready" or "evidence" in entry:
            _text(entry.get("evidence"))
        matches = milestones.get(key) == (producer, version)
        if tracked and state == "ready":
            if not matches:
                raise WorkflowError("ready signal does not match a planned milestone")
            next_tasks = _names(entry.get("next_tasks"))
            if not next_tasks:
                raise WorkflowError("ready signal must name planned next tasks")
            if any(
                task not in task_requirements or key not in task_requirements[task]
                for task in next_tasks
            ):
                raise WorkflowError("ready signal names a task without this dependency")
            ready_for_tasks.setdefault(key, set()).update(next_tasks)
        # Progress is informational and cannot release or revoke a milestone.
        if state != "progress" and matches:
            signals.setdefault(key, set()).add(state)

    capacity = _object(plan["capacity"], ("budget", "charged", "occupied"))
    budget, charged = _count(capacity["budget"]), _count(capacity["charged"])
    occupied = set(_names(capacity["occupied"]))

    claims = {}
    for entry in _list(plan["claims"]):
        entry = _object(entry, ("task", "inputs", "state"))
        task, state = _text(entry["task"]), _text(entry["state"])
        if state not in ("claimed", "uncertain", "completed"):
            raise WorkflowError("invalid claim state")
        claims.setdefault(task, []).append((_inputs(entry["inputs"]), state))

    active = {task for task, entries in claims.items()
              if any(state in ("claimed", "uncertain") for _, state in entries)}
    for task, _, _, resources in tasks:
        if task in active:
            occupied.update(resources)
    slots = max(0, budget - max(charged, len(active)))

    ready, deferred = [], []
    task_details = []
    for task, requires, eligible, resources in tasks:
        inputs = {key: milestones[key][1] for key in sorted(requires)}
        milestone_inputs = {
            key: {"producer": milestones[key][0], "version": milestones[key][1]}
            for key in sorted(requires)
        }
        dependencies = []
        dependency_states = {}
        for key in requires:
            states = signals.get(key, set())
            if tracked:
                state = next((s for s in ("withdrawn", "blocked") if s in states), None)
                if state is None:
                    state = "ready" if task in ready_for_tasks.get(key, set()) else "missing"
            else:
                state = next((s for s in ("withdrawn", "blocked", "ready") if s in states), "missing")
            state = state or "missing"
            dependency_states[key] = state
            if state != "ready":
                dependencies.append({"id": key, "state": state})
        deferred_reason = (terminal_reasons or {}).get(task)
        if deferred_reason:
            pass
        elif not eligible:
            deferred_reason = "ineligible"
        elif dependencies:
            deferred_reason = "dependency"

        # Keep the existing proposal ordering and reason precedence.
        if deferred_reason:
            pass
        else:
            existing = claims.get(task, [])
            claim_state = next(
                (state for state in ("uncertain", "claimed", "completed")
                 if any(s == state and (s != "completed" or old == inputs) for old, s in existing)),
                None,
            )
            if claim_state:
                deferred_reason = claim_state
            else:
                conflicts = sorted(resources & occupied)
                if conflicts:
                    deferred_reason = "resource"
                elif not slots:
                    deferred_reason = "capacity"
                else:
                    ready.append({"task": task, "inputs": inputs})
                    occupied.update(resources)
                    slots -= 1

        all_dependencies_ready = not dependencies
        blocked = any(state in ("blocked", "withdrawn") for state in dependency_states.values())
        exact_claims = claims.get(task, [])
        task_details.append(
            {
                "task": task,
                "inputs": inputs,
                "milestone_inputs": milestone_inputs,
                "confirmed": all_dependencies_ready,
                "eligible": eligible,
                "blocked": blocked,
                "reason": deferred_reason,
                "completed_claim": any(state == "completed" and old == inputs
                                       for old, state in exact_claims),
                "claimed_inputs": [old for old, state in exact_claims if state == "claimed"],
            }
        )

        if deferred_reason is None:
            continue
        if deferred_reason == "dependency":
            deferred.append({"task": task, "reason": deferred_reason, "dependencies": dependencies})
        elif deferred_reason == "resource":
            deferred.append(
                {"task": task, "reason": deferred_reason, "resources": sorted(resources & occupied)}
            )
        else:
            deferred.append({"task": task, "reason": deferred_reason})
    details = {
        "queue_scope": queue_scope,
        "tasks": task_details,
        "handoff_events": _list(plan.get("handoff_events", [])) if tracked else [],
    }
    if tracked and len(details["handoff_events"]) > MAX_HANDOFF_EVENTS:
        raise WorkflowError("too many handoff events")
    return {"ready": ready, "deferred": deferred, "remaining_slots": slots}, details


def select_ready(plan: object) -> dict:
    """Select in queue order. The caller must reserve claims before dispatch."""
    return _evaluate(plan, tracked=False)[0]


def default_state_path() -> Path:
    """Return one per-user state path outside the installed package."""
    configured = os.environ.get("CODEX_HOME")
    root = Path(configured).expanduser() if configured else Path.home() / ".codex"
    return root / "workflow-state" / "handoff-metrics.json"


def _state_path(value: str | Path | None) -> Path:
    path = Path(value).expanduser() if value is not None else default_state_path()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def _utc(value: datetime | None = None) -> datetime:
    value = datetime.now(timezone.utc) if value is None else value
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise WorkflowError("invalid UTC timestamp")
    return value.astimezone(timezone.utc)


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_utc(value: object, *, default: datetime | None = None) -> datetime:
    if value is None:
        return _utc(default)
    text = _text(value)
    if not text.endswith("Z"):
        raise WorkflowError("handoff timestamps must use UTC Z")
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError:
        raise WorkflowError("invalid UTC timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise WorkflowError("invalid UTC timestamp")
    return parsed.astimezone(timezone.utc)


def _fingerprint(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@contextmanager
def _state_lock(path: Path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(path.name + ".lock")
        if path.is_symlink() or lock_path.is_symlink():
            raise WorkflowError("handoff state path cannot be a symbolic link")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        locked = False
        try:
            if os.name == "nt":
                import msvcrt

                # Windows can lock beyond EOF without first writing a byte.
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
            locked = True
            yield
        finally:
            if locked:
                if os.name == "nt":
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
    except WorkflowError:
        raise
    except OSError:
        raise WorkflowError("cannot lock handoff state") from None


def _empty_state() -> dict:
    return {"schema": STATE_SCHEMA, "records": []}


def _hex_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in _HEX_32 for character in value)
    )


def _read_state(path: Path) -> dict:
    if path.is_symlink():
        raise WorkflowError("handoff state path cannot be a symbolic link")
    if not path.exists():
        return _empty_state()
    try:
        if not path.is_file():
            raise WorkflowError("handoff state is not a regular file")
        with path.open("rb") as stream:
            data = stream.read(MAX_STATE_BYTES + 1)
        if len(data) > MAX_STATE_BYTES:
            raise WorkflowError("handoff state exceeds its size limit")
        value = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
    except WorkflowError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError):
        raise WorkflowError("cannot read valid handoff state") from None
    if not isinstance(value, dict) or set(value) != {"schema", "records"}:
        raise WorkflowError("invalid handoff state fields")
    if type(value["schema"]) is not int or value["schema"] != STATE_SCHEMA:
        raise WorkflowError("unsupported handoff state schema")
    records = value["records"]
    if not isinstance(records, list) or len(records) > MAX_TRACKED_RECORDS:
        raise WorkflowError("invalid handoff record count")
    required = {
        "key", "scope_key", "task_key", "input_key", "run_id", "ready_at",
        "status", "reasons", "started_at", "delay_seconds",
    }
    seen_keys, seen_runs = set(), set()
    for record in records:
        if not isinstance(record, dict) or set(record) != required:
            raise WorkflowError("invalid handoff record fields")
        if any(not _hex_digest(record[name]) for name in ("key", "scope_key", "task_key", "input_key")):
            raise WorkflowError("invalid handoff record key")
        if not isinstance(record["run_id"], str) or len(record["run_id"]) != 32 or any(
            character not in _HEX_32 for character in record["run_id"]
        ):
            raise WorkflowError("invalid handoff run ID")
        if record["key"] in seen_keys or record["run_id"] in seen_runs:
            raise WorkflowError("duplicate handoff record")
        seen_keys.add(record["key"])
        seen_runs.add(record["run_id"])
        ready_at = _parse_utc(record["ready_at"])
        if record["status"] not in ("pending", "started", "invalidated", "closed"):
            raise WorkflowError("invalid handoff record state")
        reasons = record["reasons"]
        if (
            not isinstance(reasons, list)
            or any(reason not in REASON_CODES for reason in reasons)
            or len(set(reasons)) != len(reasons)
        ):
            raise WorkflowError("invalid handoff reasons")
        if record["status"] == "started":
            started_at = _parse_utc(record["started_at"])
            delay = record["delay_seconds"]
            if type(delay) not in (int, float) or not math.isfinite(delay) or delay < 0:
                raise WorkflowError("invalid handoff delay")
            if started_at < ready_at:
                raise WorkflowError("invalid handoff timestamps")
        elif record["started_at"] is not None or record["delay_seconds"] is not None:
            raise WorkflowError("invalid pending handoff fields")
    return value


def _write_state(path: Path, state: dict) -> None:
    encoded = json.dumps(state, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(encoded) > MAX_STATE_BYTES:
        raise WorkflowError("handoff state exceeds its size limit")
    if path.is_symlink():
        raise WorkflowError("handoff state path cannot be a symbolic link")
    temporary = None
    try:
        descriptor, name = tempfile.mkstemp(prefix=".handoff-", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except WorkflowError:
        raise
    except OSError:
        raise WorkflowError("cannot safely write handoff state") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


def _identities(queue_scope: str, detail: dict) -> dict:
    inputs = [
        [key, detail["milestone_inputs"][key]["producer"], detail["milestone_inputs"][key]["version"]]
        for key in sorted(detail["milestone_inputs"])
    ]
    return {
        "scope_key": _fingerprint(["scope", queue_scope]),
        "task_key": _fingerprint(["task", queue_scope, detail["task"]]),
        "input_key": _fingerprint(["inputs", inputs]),
        "key": _fingerprint(["record", queue_scope, detail["task"], inputs]),
    }


def _make_room(records: dict[str, dict]) -> None:
    while len(records) >= MAX_TRACKED_RECORDS:
        started = [record for record in records.values() if record["status"] == "started"]
        if not started:
            raise WorkflowError("handoff state is full of pending or unexpired records")
        oldest = min(started, key=lambda record: record["started_at"])
        del records[oldest["key"]]


def _expire_records(records: dict[str, dict], now: datetime) -> None:
    for key, record in list(records.items()):
        age = now - _parse_utc(record["ready_at"])
        if record["status"] == "pending" and age > MAX_PENDING_AGE:
            record["status"] = "invalidated"
            record["started_at"] = None
            record["delay_seconds"] = None
        if record["status"] in ("invalidated", "closed") and age > MAX_TOMBSTONE_AGE:
            del records[key]


def _parse_event(value: object) -> dict:
    if not isinstance(value, dict) or "type" not in value:
        raise WorkflowError("invalid handoff event")
    kind = _text(value["type"])
    if kind == "started":
        event = _object(value, ("type", "run_id", "native_start"), ("at",))
        if event["native_start"] is not True:
            raise WorkflowError("start event requires coordinator native-start acknowledgement")
        return {
            "type": kind,
            "run_id": _opaque_id(event["run_id"]),
            "at": _parse_utc(event.get("at")) if "at" in event else None,
        }
    if kind == "deferred":
        event = _object(value, ("type", "run_id", "reason"))
        reason = _text(event["reason"])
        if reason not in REASON_CODES:
            raise WorkflowError("invalid handoff wait reason")
        return {"type": kind, "run_id": _opaque_id(event["run_id"]), "reason": reason}
    raise WorkflowError("invalid handoff event type")


def track_ready(plan: object, state_path: str | Path | None = None, *, now: datetime | None = None) -> dict:
    """Evaluate a tracked queue and persist only opaque readiness and start data."""
    result, details = _evaluate(plan, tracked=True)
    now_utc = _utc(now)
    path = _state_path(state_path)

    with _state_lock(path):
        state = _read_state(path)
        records = {record["key"]: record for record in state["records"]}
        _expire_records(records, now_utc)
        current_details = {}
        current_task_keys = {}
        identity_by_detail = {}
        for detail in details["tasks"]:
            identity = _identities(details["queue_scope"], detail)
            identity_by_detail[detail["task"]] = identity
            current_details[identity["key"]] = detail
            current_task_keys[identity["task_key"]] = detail

        scope_key = _fingerprint(["scope", details["queue_scope"]])
        for record in records.values():
            if record["scope_key"] != scope_key or record["status"] != "pending":
                continue
            current = current_task_keys.get(record["task_key"])
            if current is None:
                continue
            identity = identity_by_detail[current["task"]]
            if record["input_key"] != identity["input_key"] or current["blocked"]:
                record["status"] = "invalidated"
                record["started_at"] = None
                record["delay_seconds"] = None

        # Terminal records must be excluded before allocating slots or resources.
        terminal_reasons = {}
        for detail in details["tasks"]:
            if not detail["confirmed"] or detail["blocked"]:
                continue
            identity = identity_by_detail[detail["task"]]
            record = records.get(identity["key"])
            if record is not None and record["status"] in ("invalidated", "closed"):
                terminal_reasons[detail["task"]] = (
                    "invalidated" if record["status"] == "invalidated" else "completed"
                )
            elif (record is not None and record["status"] == "started"
                  and detail["reason"] in (None, "resource", "capacity")):
                # An acknowledged start survives a stale plan that omits its claim.
                # It does not establish whether the worker is still running.
                terminal_reasons[detail["task"]] = "started"
        if terminal_reasons:
            result, details = _evaluate(plan, tracked=True, terminal_reasons=terminal_reasons)
            current_details = {
                identity_by_detail[detail["task"]]["key"]: detail for detail in details["tasks"]
            }

        run_ids = {}
        for detail in details["tasks"]:
            if not detail["confirmed"]:
                continue
            identity = identity_by_detail[detail["task"]]
            record = records.get(identity["key"])
            if detail["completed_claim"]:
                if record is not None and record["status"] == "pending":
                    record["status"] = "closed"
                    record["started_at"] = None
                    record["delay_seconds"] = None
                continue
            if record is None:
                _make_room(records)
                record = {
                    **identity,
                    "run_id": uuid.uuid4().hex,
                    "ready_at": _format_utc(now_utc),
                    "status": "pending",
                    "reasons": [],
                    "started_at": None,
                    "delay_seconds": None,
                }
                records[identity["key"]] = record
            if record["status"] == "pending":
                reason = detail["reason"]
                if reason in ("capacity", "resource", "ineligible") and reason not in record["reasons"]:
                    record["reasons"].append(reason)
                    record["reasons"].sort(key=REASON_CODES.index)
            if record["status"] in ("pending", "started"):
                run_ids[identity["key"]] = record["run_id"]

        by_run_id = {record["run_id"]: record for record in records.values()}
        try:
            for raw_event in details["handoff_events"]:
                event = _parse_event(raw_event)
                record = by_run_id.get(event["run_id"])
                if record is None or record["scope_key"] != scope_key:
                    raise WorkflowError("handoff event does not match this tracked queue")
                if record["status"] == "started":
                    continue
                if record["status"] != "pending":
                    raise WorkflowError("handoff event is stale or no longer pending")
                detail = current_details.get(record["key"])
                if detail is None or not detail["confirmed"] or detail["blocked"]:
                    raise WorkflowError("handoff event does not match current confirmed inputs")
                if event["type"] == "deferred":
                    fixed_reasons = ("capacity", "resource", "ineligible")
                    if (
                        detail["reason"] in fixed_reasons or event["reason"] in fixed_reasons
                    ) and event["reason"] != detail["reason"]:
                        raise WorkflowError("fixed handoff reason was not confirmed by the queue plan")
                    if event["reason"] not in record["reasons"]:
                        record["reasons"].append(event["reason"])
                        record["reasons"].sort(key=REASON_CODES.index)
                    continue

                if not detail["eligible"] or not any(
                    inputs == detail["inputs"] for inputs in detail["claimed_inputs"]
                ):
                    raise WorkflowError("start event does not match current eligible inputs and claim")
                started_at = event["at"] or now_utc
                ready_at = _parse_utc(record["ready_at"])
                if started_at < ready_at or started_at > now_utc:
                    raise WorkflowError("start time is outside the confirmed readiness interval")
                record["status"] = "started"
                record["started_at"] = _format_utc(started_at)
                record["delay_seconds"] = (started_at - ready_at).total_seconds()
                run_ids[record["key"]] = record["run_id"]
        except WorkflowError:
            state["records"] = sorted(records.values(), key=lambda record: (record["ready_at"], record["run_id"]))
            _write_state(path, state)
            raise

        terminal_reasons = {}
        for detail in details["tasks"]:
            if not detail["confirmed"] or detail["blocked"]:
                continue
            identity = identity_by_detail[detail["task"]]
            record = records.get(identity["key"])
            if record is not None and record["status"] in ("invalidated", "closed"):
                terminal_reasons[detail["task"]] = (
                    "invalidated" if record["status"] == "invalidated" else "completed"
                )
        if terminal_reasons:
            result["ready"] = [item for item in result["ready"] if item["task"] not in terminal_reasons]
            deferred_by_task = {item["task"]: item for item in result["deferred"]}
            for task, reason in terminal_reasons.items():
                item = deferred_by_task.get(task)
                if item is None:
                    deferred_by_task[task] = {"task": task, "reason": reason}
                else:
                    item.clear()
                    item.update({"task": task, "reason": reason})
            task_order = {detail["task"]: index for index, detail in enumerate(details["tasks"])}
            result["deferred"] = sorted(deferred_by_task.values(), key=lambda item: task_order[item["task"]])

        state["records"] = sorted(records.values(), key=lambda record: (record["ready_at"], record["run_id"]))
        _write_state(path, state)

    for group in ("ready", "deferred"):
        for item in result[group]:
            identity = identity_by_detail[item["task"]]
            run_id = run_ids.get(identity["key"])
            if run_id is not None:
                item["run_id"] = run_id
    return result


def handoff_stats(state_path: str | Path | None = None) -> dict:
    """Read aggregate local delay statistics without returning queue identifiers."""
    state = _read_state(_state_path(state_path))
    started = [record for record in state["records"] if record["status"] == "started"]
    delays = sorted(float(record["delay_seconds"]) for record in started)
    reason_counts = {
        reason: sum(reason in record["reasons"] for record in started)
        for reason in REASON_CODES
    }
    now = _utc()
    pending = [
        record for record in state["records"]
        if record["status"] == "pending"
        and now - _parse_utc(record["ready_at"]) <= MAX_PENDING_AGE
    ]
    pending_reasons = {
        reason: sum(reason in record["reasons"] for record in pending)
        for reason in REASON_CODES
    }
    tail = delays[math.ceil(0.9 * len(delays)) - 1] if delays else None
    return {
        "count": len(delays),
        "pending": len(pending),
        "pending_reasons": pending_reasons,
        "pending_without_reason": sum(not record["reasons"] for record in pending),
        "median_seconds": round(statistics.median(delays), 3) if delays else None,
        "p90_seconds": round(tail, 3) if tail is not None else None,
        "max_seconds": round(max(delays), 3) if delays else None,
        "reasons": reason_counts,
    }
