#!/usr/bin/env python3
"""Compile deployment-scoped Codex rollout token usage without reading prose."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator


DEPLOYMENT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MARKER_PREFIX = "codex-workflow-deployment-start:"
TOOL_OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output"})
WAIT_TOOL_NAMES = frozenset({"wait", "wait_agent", "sleep", "clock__sleep"})
COMPACTION_TYPES = frozenset(
    {"compacted", "compaction", "compaction_started", "compaction_completed"}
)


class ReportError(ValueError):
    """Raised when rollout evidence cannot support a trustworthy report."""


@dataclass(frozen=True)
class Session:
    session_id: str
    path: Path
    timestamp: datetime
    parent_id: str | None
    task_name: str | None
    role: str | None
    segments: tuple[Path, ...] = ()


@dataclass
class Usage:
    rollouts: int = 0
    cached_input_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, other: "Usage") -> None:
        self.rollouts += other.rollouts
        self.cached_input_tokens += other.cached_input_tokens
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens


@dataclass
class Row:
    agent: str
    quantity: int
    usage: Usage
    first_activity: datetime


@dataclass
class ProfileRow:
    agent: str
    sessions: int = 0
    raw_usage: Usage = field(default_factory=Usage)
    own_usage: Usage = field(default_factory=Usage)
    inherited_usage: Usage = field(default_factory=Usage)
    inherited_token_events: int = 0
    possible_inherited_token_events: int = 0
    unmeasured_token_events: int = 0
    repeated_token_deliveries: int = 0
    ambiguous_token_repeats: int = 0
    counter_resets: int = 0
    tool_call_ids: set[str] = field(default_factory=set)
    inherited_tool_events: int = 0
    repeated_tool_deliveries: int = 0
    unattributed_tool_events: int = 0
    wait_call_ids: set[str] = field(default_factory=set)
    wait_intervals: list[tuple[datetime, datetime]] = field(default_factory=list)
    unresolved_waits: int = 0
    compaction_markers: int = 0


def parse_time(raw: str, *, field: str) -> datetime:
    if not isinstance(raw, str) or not raw:
        raise ReportError(f"{field} must be a non-empty RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as error:
        raise ReportError(f"invalid {field}") from error
    if parsed.tzinfo is None:
        raise ReportError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def iter_jsonl(path: Path, warnings: list[str]) -> Iterator[dict[str, Any]]:
    try:
        with path.open("rb") as stream:
            line_number = 0
            while True:
                line = stream.readline()
                if not line:
                    break
                line_number += 1
                try:
                    value = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    if not line.endswith(b"\n"):
                        warnings.append(
                            f"ignored incomplete trailing record in {path.name}"
                        )
                        break
                    raise ReportError(
                        f"malformed JSONL record {path.name}:{line_number}"
                    ) from error
                if not isinstance(value, dict):
                    raise ReportError(
                        f"JSONL record is not an object: {path.name}:{line_number}"
                    )
                yield value
    except OSError as error:
        raise ReportError(f"cannot read rollout {path}: {error}") from error


def session_from_path(path: Path, warnings: list[str]) -> Session | None:
    for index, record in enumerate(iter_jsonl(path, warnings)):
        if record.get("type") != "session_meta":
            if index >= 127:
                break
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            raise ReportError(f"invalid session metadata in {path.name}")
        session_id = payload.get("id") or payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise ReportError(f"session metadata has no ID in {path.name}")
        timestamp = parse_time(
            payload.get("timestamp") or record.get("timestamp"),
            field=f"session timestamp in {path.name}",
        )
        parent_id = task_name = role = None
        source = payload.get("source")
        if isinstance(source, dict):
            subagent = source.get("subagent")
            if isinstance(subagent, dict):
                spawn = subagent.get("thread_spawn")
                if isinstance(spawn, dict):
                    parent_id = _optional_string(spawn.get("parent_thread_id"))
                    task_name = _optional_string(spawn.get("agent_path"))
                    role = _optional_string(spawn.get("agent_role"))
        return Session(session_id, path, timestamp, parent_id, task_name, role)
    return None


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def session_records(session: Session, warnings: list[str]) -> Iterator[dict[str, Any]]:
    for path in session.segments or (session.path,):
        yield from iter_jsonl(path, warnings)


def _joined_session(matches: list[Session], warnings: list[str]) -> Session:
    """Join only a proven abort followed by a new turn of the same session."""
    ordered = sorted(matches, key=lambda session: session.timestamp)
    identity = previous_end = None
    previous_turns: set[str] = set()
    for position, session in enumerate(ordered):
        meta = None
        times = []
        lifecycle = []
        error = f"duplicate rollout session ID: {session.session_id}"
        for record in iter_jsonl(session.path, warnings):
            payload = record.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            if record.get("type") == "session_meta":
                if meta is not None:
                    raise ReportError(error)
                meta = payload
            times.append(parse_time(record.get("timestamp"), field="segment timestamp"))
            if record.get("type") == "event_msg" and payload.get("type") in {
                "task_started", "task_complete", "turn_aborted", "task_aborted"
            }:
                lifecycle.append((payload.get("type"), payload.get("turn_id")))
        fields = ("id", "session_id", "source", "thread_source", "originator", "cwd",
                  "history_mode", "model_provider", "base_instructions")
        shared = meta.get("session_id") if meta else None
        if (not meta or meta.get("id") != session.session_id or
                not isinstance(shared, str) or not shared.strip() or
                (shared != session.session_id and not (session.parent_id and session.role)) or
                ("parent_thread_id" in meta and meta["parent_thread_id"] != session.parent_id) or
                any(key not in meta for key in fields) or not times or not lifecycle):
            raise ReportError(error)
        current = ([meta[key] for key in fields], meta.get("parent_thread_id"),
                   session.parent_id, session.task_name, session.role)
        if identity is not None and current != identity:
            raise ReportError(error)
        if position and (previous_end >= session.timestamp or min(times) < session.timestamp):
            raise ReportError(error)
        if position < len(ordered) - 1 and lifecycle[-1][0] not in {"turn_aborted", "task_aborted"}:
            raise ReportError(error)
        turns: set[str] = set()
        active = None
        for kind, turn in lifecycle:
            if not isinstance(turn, str) or not turn:
                raise ReportError(error)
            if kind == "task_started":
                if active is not None or turn in turns or turn in previous_turns:
                    raise ReportError(error)
                turns.add(turn)
                active = turn
            else:
                if active != turn:
                    raise ReportError(error)
                active = None
        previous_turns.update(turns)
        identity = current
        previous_end = max(times)
    first = ordered[0]
    return Session(first.session_id, first.path, first.timestamp, first.parent_id,
                   first.task_name, first.role, tuple(session.path for session in ordered))


def build_index(
    sessions_root: Path, warnings: list[str], *,
    root_id: str | None = None, caller_id: str | None = None,
) -> dict[str, Session]:
    if not sessions_root.is_dir():
        raise ReportError(f"Codex sessions directory is missing: {sessions_root}")
    candidates: dict[str, list[Session]] = defaultdict(list)
    for path in sessions_root.rglob("*.jsonl"):
        if not path.is_file():
            continue
        session = session_from_path(path, warnings)
        if session is None:
            continue
        candidates[session.session_id].append(session)

    def unique(session_id: str) -> Session | None:
        matches = candidates.get(session_id, [])
        if len(matches) > 1:
            return _joined_session(matches, warnings)
        return matches[0] if matches else None

    if root_id is None and caller_id is None:
        return {key: unique(key) for key in candidates}
    if root_id is None:
        caller = unique(caller_id)
        if caller is None:
            return {}
        root_id = caller.parent_id
        if root_id is None:
            return {caller.session_id: caller}

    # Include every candidate parent edge so conflicting in-scope IDs fail closed.
    by_parent: dict[str, set[str]] = defaultdict(set)
    for matches in candidates.values():
        for session in matches:
            if session.parent_id:
                by_parent[session.parent_id].add(session.session_id)
    result: dict[str, Session] = {}
    pending = deque([root_id])
    visited: set[str] = set()
    while pending:
        session_id = pending.popleft()
        if session_id in visited:
            continue
        visited.add(session_id)
        session = unique(session_id)
        if session is not None:
            result[session_id] = session
            pending.extend(by_parent.get(session_id, ()))
    return result


def message_texts(
    record: dict[str, Any], *, roles: frozenset[str]
) -> Iterable[str]:
    if record.get("type") != "response_item":
        return ()
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return ()
    if payload.get("type") != "message" or payload.get("role") not in roles:
        return ()
    content = payload.get("content")
    if not isinstance(content, list):
        return ()
    return tuple(
        item.get("text")
        for item in content
        if isinstance(item, dict)
        and item.get("type") in {"input_text", "output_text"}
        and isinstance(item.get("text"), str)
    )


def user_texts(record: dict[str, Any]) -> Iterable[str]:
    return message_texts(record, roles=frozenset({"user"}))


def record_time(record: dict[str, Any], *, path: Path) -> datetime:
    return parse_time(record.get("timestamp"), field=f"record timestamp in {path.name}")


def find_boundary(
    root: Session, deployment_id: str, warnings: list[str]
) -> datetime:
    marker = f"{MARKER_PREFIX} {deployment_id}"
    marker_pattern = re.compile(re.escape(marker) + r"(?![A-Za-z0-9_-])")
    marker_times: list[datetime] = []
    for record in session_records(root, warnings):
        texts = message_texts(record, roles=frozenset({"assistant"}))
        if any(marker_pattern.search(text) for text in texts):
            marker_times.append(record_time(record, path=root.path))
    if not marker_times:
        raise ReportError(
            f"deployment marker {marker!r} was not found in the main-agent rollout"
        )
    return min(marker_times)


def descendants(root_id: str, index: dict[str, Session]) -> list[Session]:
    by_parent: dict[str, list[Session]] = defaultdict(list)
    for session in index.values():
        if session.parent_id is not None:
            by_parent[session.parent_id].append(session)
    result: list[Session] = []
    queue = deque([root_id])
    seen = {root_id}
    while queue:
        parent = queue.popleft()
        for child in sorted(
            by_parent.get(parent, ()), key=lambda item: (item.timestamp, item.session_id)
        ):
            if child.session_id in seen:
                raise ReportError(f"cycle in session ancestry at {child.session_id}")
            seen.add(child.session_id)
            result.append(child)
            queue.append(child.session_id)
    return result


def _token_integer(value: Any, *, field: str, path: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ReportError(f"invalid {field} in {path.name}")
    return value


def usage_from_record(record: dict[str, Any], path: Path) -> Usage | None:
    if record.get("type") != "event_msg":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    if not isinstance(info, dict):
        return None
    usage = info.get("last_token_usage")
    if not isinstance(usage, dict):
        return None
    input_tokens = _token_integer(
        usage.get("input_tokens"), field="input token count", path=path
    )
    output_tokens = _token_integer(
        usage.get("output_tokens"), field="output token count", path=path
    )
    cached = usage.get("cached_input_tokens")
    if cached is None:
        details = usage.get("input_tokens_details")
        if isinstance(details, dict):
            cached = details.get("cached_tokens")
    cached_tokens = _token_integer(
        cached, field="cached-input token count", path=path
    )
    if cached_tokens > input_tokens:
        raise ReportError(f"cached-input tokens exceed input tokens in {path.name}")
    return Usage(1, cached_tokens, input_tokens, output_tokens)


def compile_rows(
    root: Session,
    index: dict[str, Session],
    start: datetime,
    end: datetime,
    warnings: list[str],
    usage_by_session: dict[str, Usage] | None = None,
) -> list[Row]:
    if usage_by_session is None:
        usage_by_session = {}
        profile_deployment(root, index, start, end, warnings, usage_by_session, tokens_only=True)
    grouped_usage: dict[str, Usage] = defaultdict(Usage)
    grouped_tasks: dict[str, set[str]] = defaultdict(set)
    first_activity: dict[str, datetime] = {}

    for child in descendants(root.session_id, index):
        usage = usage_by_session[child.session_id]
        spawned_in_window = start <= child.timestamp <= end
        if not spawned_in_window and usage.rollouts == 0:
            continue
        role = child.role or "unclassified"
        task_name = child.task_name or f"session:{child.session_id}"
        grouped_usage[role].add(usage)
        grouped_tasks[role].add(task_name)
        activity = max(start, child.timestamp)
        first_activity[role] = min(first_activity.get(role, activity), activity)

    rows = [
        Row(role, len(grouped_tasks[role]), usage, first_activity[role])
        for role, usage in grouped_usage.items()
    ]
    rows.sort(key=lambda row: (row.first_activity, row.agent))
    rows.append(Row("main agent", 1, usage_by_session[root.session_id], start))
    return rows


def _is_token_count_record(record: dict[str, Any]) -> bool:
    payload = record.get("payload")
    return (
        record.get("type") == "event_msg"
        and isinstance(payload, dict)
        and payload.get("type") == "token_count"
    )


def _token_signature(record: dict[str, Any]) -> bytes:
    # Keep only a digest, not a second copy of every journal payload. A stable
    # ID alone is insufficient: the projected event must also agree, including
    # last usage and cumulative counters. Redeliveries may change timestamps.
    fields = {key: value for key, value in record.items() if key != "timestamp"}
    encoded = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).digest()


def _stable_event_id(record: dict[str, Any]) -> str | None:
    payload = record.get("payload")
    candidates = [record]
    if isinstance(payload, dict):
        candidates.append(payload)
        info = payload.get("info")
        if isinstance(info, dict):
            candidates.append(info)
    for candidate in candidates:
        for key in ("event_id", "record_id"):
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


def _tool_call(record: dict[str, Any]) -> tuple[str | None, str] | None:
    if record.get("type") != "response_item":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    kind = payload.get("type")
    if not isinstance(kind, str) or not kind.endswith("_call"):
        return None
    call_id = payload.get("call_id") or payload.get("id")
    if not isinstance(call_id, str) or not call_id:
        call_id = None
    name = payload.get("name") or payload.get("tool_name")
    return call_id, name if isinstance(name, str) and name else str(kind)


def _is_wait_tool(name: str) -> bool:
    leaf = name.rsplit(".", 1)[-1].split("__")[-1]
    return leaf in WAIT_TOOL_NAMES


def _tool_output_id(record: dict[str, Any]) -> str | None:
    if record.get("type") != "response_item":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict) or payload.get("type") not in TOOL_OUTPUT_TYPES:
        return None
    call_id = payload.get("call_id")
    return call_id if isinstance(call_id, str) and call_id else None


def _compaction_marker(record: dict[str, Any]) -> bool:
    if record.get("type") in COMPACTION_TYPES:
        return True
    payload = record.get("payload")
    return isinstance(payload, dict) and payload.get("type") in COMPACTION_TYPES


def _profile_timestamp(
    record: dict[str, Any], path: Path, warnings: list[str]
) -> datetime | None:
    raw = record.get("timestamp")
    if not isinstance(raw, str) or not raw:
        warnings.append(f"profile event has no timestamp in {path.name}")
        return None
    try:
        return parse_time(raw, field=f"record timestamp in {path.name}")
    except ReportError:
        warnings.append(f"profile event has an invalid timestamp in {path.name}")
        return None


def _cumulative_counters(record: dict[str, Any]) -> dict[str, int] | None:
    payload = record.get("payload")
    info = payload.get("info") if isinstance(payload, dict) else None
    totals = info.get("total_token_usage") if isinstance(info, dict) else None
    if not isinstance(totals, dict):
        return None
    result: dict[str, int] = {}
    for field in ("input_tokens", "output_tokens"):
        value = totals.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        result[field] = value
    cached = totals.get("cached_input_tokens")
    if cached is None:
        details = totals.get("input_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0:
        result["cached_input_tokens"] = cached
    return result


@dataclass
class _SessionUsage:
    spawned: datetime
    parent: _SessionUsage | None
    own: Usage = field(default_factory=Usage)
    ordered: list[tuple[datetime, bytes]] = field(default_factory=list)
    earliest: dict[bytes, datetime] = field(default_factory=dict)
    exact_prefix: bool = True
    previous_counters: dict[str, int] | None = None

    def _matches_ancestor(self, signature: bytes, timestamp: datetime) -> bool:
        # A grandparent's event must predate the fork into this branch, not
        # merely the later creation of the grandchild. Never infer from siblings.
        branch = self
        while branch.parent is not None:
            timestamp = min(timestamp, branch.spawned)
            source = branch.parent.earliest.get(signature)
            if source is not None and source <= timestamp:
                return True
            branch = branch.parent
        return False

    def add(
        self,
        record: dict[str, Any],
        timestamp: datetime,
        usage: Usage | None,
        in_window: bool,
        row: ProfileRow,
        seen: set[str | bytes],
    ) -> None:
        if in_window:
            if usage is None:
                row.unmeasured_token_events += 1
            else:
                row.raw_usage.add(usage)

        signature = _token_signature(record)
        event_id = _stable_event_id(record)
        position = len(self.ordered)
        # Legacy journals lack IDs. An unchanged direct-parent prefix strictly
        # before the worker existed is independently corroborated history.
        self.exact_prefix = (
            self.exact_prefix and self.parent is not None and timestamp < self.spawned
            and position < len(self.parent.ordered)
            and self.parent.ordered[position] == (timestamp, signature)
        )
        self.ordered.append((timestamp, signature))
        previous = self.earliest.get(signature)
        if previous is None or timestamp < previous:
            self.earliest[signature] = timestamp
        matches_ancestor = self._matches_ancestor(signature, timestamp)
        # A match anywhere else is only a reason to warn. Dropping usage
        # requires the same journal or a proven ancestor, never this set.
        identity = event_id if event_id is not None else signature
        ambiguous_repeat = identity in seen
        seen.add(identity)
        if self.exact_prefix or (event_id is not None and matches_ancestor):
            if in_window and usage is not None:
                row.inherited_usage.add(usage)
                row.inherited_token_events += 1
            return
        if event_id is not None and previous is not None:
            if in_window and usage is not None:
                row.repeated_token_deliveries += 1
            return

        if in_window and usage is not None:
            if matches_ancestor:
                row.possible_inherited_token_events += 1
            elif ambiguous_repeat:
                row.ambiguous_token_repeats += 1
            row.own_usage.add(usage)
            self.own.add(usage)
        # Ambiguous history stays in the totals but must not establish a
        # counter baseline. Compare only this session's own observations.
        if matches_ancestor or ambiguous_repeat:
            return
        counters = _cumulative_counters(record)
        if counters is None:
            return
        prior = self.previous_counters
        if in_window and prior is not None and any(
            counters[key] < prior[key] for key in counters.keys() & prior.keys()
        ):
            row.counter_resets += 1
        self.previous_counters = counters


def _interval_union_seconds(
    intervals: list[tuple[datetime, datetime]],
) -> float:
    if not intervals:
        return 0.0
    merged: list[list[datetime]] = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return sum((end - start).total_seconds() for start, end in merged)


def _fork_mode(record: dict[str, Any]) -> str:
    payload = record.get("payload")
    arguments = payload.get("arguments") if isinstance(payload, dict) else None
    try:
        arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
    except ValueError:
        return "unknown"
    mode = arguments.get("fork_turns") if isinstance(arguments, dict) else None
    return mode if mode in ("all", "none") else "unknown"


def _command_start(item: dict[str, Any], ended: datetime, observed: datetime | None) -> datetime | None:
    if observed is not None and observed <= ended:
        return observed
    explicit = item.get("started_at") or item.get("startedAt")
    if isinstance(explicit, str):
        try:
            started = parse_time(explicit, field="command start")
            if started <= ended:
                return started
        except ReportError:
            pass
    duration = item.get("duration_ms", item.get("durationMs"))
    if type(duration) is int and 0 < duration <= 86_400_000:
        return ended - timedelta(milliseconds=duration)
    duration = item.get("duration")
    if isinstance(duration, dict):
        seconds, nanos = duration.get("secs"), duration.get("nanos")
        if (type(seconds) is int and type(nanos) is int and 0 <= seconds <= 86_400 and
                0 <= nanos < 1_000_000_000 and (seconds or nanos) and
                (seconds < 86_400 or nanos == 0)):
            return ended - timedelta(seconds=seconds, microseconds=nanos // 1000)
    return None


def profile_deployment(
    root: Session,
    index: dict[str, Session],
    start: datetime,
    cutoff: datetime,
    warnings: list[str],
    usage_by_session: dict[str, Usage] | None = None,
    *,
    tokens_only: bool = False,
) -> dict[str, Any]:
    """Attribute usage once; plain reports skip non-token journal metadata."""
    sessions = [root, *descendants(root.session_id, index)]
    records_by_session: dict[str, list[dict[str, Any]]] = {}
    profile_rows: dict[str, ProfileRow] = {}
    histories: dict[str, _SessionUsage] = {}
    seen: set[str | bytes] = set()
    fork_modes: Counter[str] = Counter()
    command_intervals: list[tuple[datetime, datetime]] = []
    command_durations_missing = 0
    if root.parent_id is not None:
        warnings.append(
            "The root's parent is outside the report scope; unverified history remains in own totals."
        )
    observed_end = start
    for session in sessions:
        agent = "main agent" if session.session_id == root.session_id else (
            session.role or "unclassified"
        )
        row = profile_rows.setdefault(agent, ProfileRow(agent))
        row.sessions += 1
        parent = histories.get(session.parent_id) if session.parent_id else None
        history = _SessionUsage(session.timestamp, parent)
        histories[session.session_id] = history
        selected: list[dict[str, Any]] = []
        command_starts: dict[str, datetime] = {}
        completed_commands: set[str] = set()
        for record in session_records(session, warnings):
            is_token = _is_token_count_record(record)
            if tokens_only and not is_token:
                continue
            raw_timestamp = record.get("timestamp")
            observed = None
            if isinstance(raw_timestamp, str) and raw_timestamp:
                try:
                    observed = parse_time(
                        raw_timestamp, field=f"record timestamp in {session.path.name}"
                    )
                except ReportError:
                    observed = None
                if observed is not None and observed <= cutoff and observed > observed_end:
                    observed_end = observed

            if is_token:
                usage = usage_from_record(record, session.path)
                if observed is None:
                    if usage is not None and usage_by_session is not None:
                        raise ReportError(f"invalid token record timestamp in {session.path.name}")
                    warnings.append(f"token event has no valid timestamp in {session.path.name}")
                    history.exact_prefix = False
                elif observed <= cutoff:
                    history.add(record, observed, usage, observed >= start, row, seen)
                continue
            payload = record.get("payload")
            if (record.get("type") == "event_msg" and isinstance(payload, dict) and
                    payload.get("type") in {"item_started", "item_completed"} and observed is not None):
                item = payload.get("item")
                if isinstance(item, dict) and item.get("type") == "CommandExecution":
                    command_id = _optional_string(item.get("id"))
                    if command_id and payload["type"] == "item_started":
                        command_starts.setdefault(command_id, observed)
                    elif (command_id and command_id not in completed_commands and
                          max(start, session.timestamp) <= observed <= cutoff):
                        completed_commands.add(command_id)
                        began = _command_start(item, observed, command_starts.get(command_id))
                        if began is None:
                            command_durations_missing += 1
                        else:
                            clipped = max(start, session.timestamp, began)
                            if clipped <= observed:
                                command_intervals.append((clipped, observed))
            call = _tool_call(record)
            if call is not None:
                call_id, name = call
                fork_mode = _fork_mode(record) if name.rsplit(".", 1)[-1].split("__")[-1] == "spawn_agent" else None
                selected.append(
                    {
                        "timestamp": raw_timestamp,
                        "type": "response_item",
                        "payload": {
                            "type": record["payload"].get("type"),
                            "call_id": call_id,
                            "name": name,
                            "fork_mode": fork_mode,
                        },
                    }
                )
                continue
            output_id = _tool_output_id(record)
            if output_id is not None:
                selected.append(
                    {
                        "timestamp": raw_timestamp,
                        "type": "response_item",
                        "payload": {
                            "type": record["payload"].get("type"),
                            "call_id": output_id,
                        },
                    }
                )
                continue
            if _compaction_marker(record):
                payload = record.get("payload")
                marker: dict[str, Any] = {"timestamp": raw_timestamp}
                if record.get("type") in COMPACTION_TYPES:
                    marker["type"] = record.get("type")
                elif isinstance(payload, dict):
                    marker["type"] = "event_msg"
                    marker["payload"] = {"type": payload.get("type")}
                selected.append(marker)
        records_by_session[session.session_id] = selected
        if usage_by_session is not None:
            usage_by_session[session.session_id] = history.own
    # Tool, wait and compaction limitations belong in the diagnostic profile,
    # not in the standard table's token evidence warnings.
    metadata_warnings: list[str] = []
    timestamps_by_session: dict[str, dict[int, datetime | None]] = {}
    for session in sessions:
        records = records_by_session[session.session_id]
        timestamps_by_session[session.session_id] = {
            id(record): _profile_timestamp(record, session.path, metadata_warnings)
            for record in records
        }

    all_wait_intervals: list[tuple[datetime, datetime]] = []
    for session in sessions:
        agent = "main agent" if session.session_id == root.session_id else (
            session.role or "unclassified"
        )
        row = profile_rows[agent]
        records = records_by_session[session.session_id]
        timestamps = timestamps_by_session[session.session_id]

        parent = index.get(session.parent_id) if session.parent_id else None
        parent_records = records_by_session.get(parent.session_id, []) if parent else []
        parent_times = timestamps_by_session.get(parent.session_id, {}) if parent else {}

        parent_call_ids: set[str] = set()
        if parent is not None:
            for record in parent_records:
                call = _tool_call(record)
                timestamp = parent_times.get(id(record))
                if (
                    call is not None
                    and call[0] is not None
                    and timestamp is not None
                    and timestamp <= session.timestamp
                ):
                    parent_call_ids.add(call[0])

        seen_tool_ids: set[str] = set()
        wait_starts: dict[str, datetime] = {}
        matched_wait_outputs: set[str] = set()
        for record in records:
            call = _tool_call(record)
            if call is None:
                continue
            call_id, name = call
            timestamp = timestamps.get(id(record))
            in_window = timestamp is not None and start <= timestamp <= cutoff
            if call_id is None:
                if in_window:
                    row.unattributed_tool_events += 1
                    if _is_wait_tool(name):
                        row.unresolved_waits += 1
                continue
            if call_id in parent_call_ids:
                if in_window:
                    row.inherited_tool_events += 1
                continue
            if call_id in seen_tool_ids:
                if in_window:
                    row.repeated_tool_deliveries += 1
                continue
            seen_tool_ids.add(call_id)
            if in_window:
                row.tool_call_ids.add(call_id)
                mode = record["payload"].get("fork_mode")
                if mode is not None:
                    fork_modes[mode] += 1
            if _is_wait_tool(name) and timestamp is not None:
                if in_window:
                    row.wait_call_ids.add(call_id)
                wait_starts[call_id] = timestamp

        for record in records:
            call_id = _tool_output_id(record)
            if call_id is None or call_id not in wait_starts or call_id in matched_wait_outputs:
                continue
            output_time = timestamps.get(id(record))
            if output_time is None:
                continue
            wait_start = wait_starts[call_id]
            if output_time < wait_start:
                matched_wait_outputs.add(call_id)
                row.unresolved_waits += 1
                metadata_warnings.append(
                    f"{session.path.name}: wait output precedes its invocation timestamp"
                )
                continue
            clipped_start = max(start, wait_start)
            clipped_end = min(cutoff, output_time)
            if clipped_end > clipped_start:
                interval = (clipped_start, clipped_end)
                row.wait_intervals.append(interval)
                all_wait_intervals.append(interval)
            matched_wait_outputs.add(call_id)

        for call_id, wait_start in wait_starts.items():
            if call_id in matched_wait_outputs or wait_start > cutoff:
                continue
            clipped_start = max(start, wait_start)
            if cutoff > clipped_start:
                interval = (clipped_start, cutoff)
                row.wait_intervals.append(interval)
                all_wait_intervals.append(interval)
            row.unresolved_waits += 1

        for record in records:
            if not _compaction_marker(record):
                continue
            timestamp = timestamps.get(id(record))
            if timestamp is not None and start <= timestamp <= cutoff:
                row.compaction_markers += 1

    rows = sorted(profile_rows.values(), key=lambda item: (item.agent != "main agent", item.agent))
    raw_total = Usage()
    own_total = Usage()
    inherited_total = Usage()
    for row in rows:
        raw_total.add(row.raw_usage)
        own_total.add(row.own_usage)
        inherited_total.add(row.inherited_usage)
        if row.possible_inherited_token_events:
            warnings.append(
                f"{row.agent}: {row.possible_inherited_token_events} token records match ancestor history but remain in own totals because replay is ambiguous"
            )
        if row.ambiguous_token_repeats:
            warnings.append(
                f"{row.agent}: {row.ambiguous_token_repeats} token records lack a stable ID, matching payload or proven ancestry; counted as ambiguous repeats"
            )
        if row.unmeasured_token_events:
            warnings.append(
                f"{row.agent}: token-count records without last-token usage were excluded from token totals"
            )
        if row.unattributed_tool_events:
            metadata_warnings.append(
                f"{row.agent}: tool events without stable call IDs cannot be deduplicated"
            )
        if row.unresolved_waits:
            metadata_warnings.append(
                f"{row.agent}: one or more wait intervals have no matching output and are reported only through the cutoff"
            )
        if row.compaction_markers:
            metadata_warnings.append(
                f"{row.agent}: compaction markers have no paired duration in the observed records"
            )

    if observed_end < start:
        observed_end = start
    return {
        "schema_version": 1,
        "deployment_id": None,
        "root_session_id": root.session_id,
        "measurement_scope": "Local rollout metadata only; this is not billed usage or quota consumption.",
        "token_semantics": "Input tokens include cached input; cached input is a subset.",
        "efficiency": {
            "worker_fork_requests": {mode: fork_modes[mode] for mode in ("all", "none", "unknown")},
            "command_duration_records": len(command_intervals),
            "command_duration_unavailable": command_durations_missing,
            "command_sum_seconds": round(sum((end - begin).total_seconds()
                                             for begin, end in command_intervals), 3),
            "command_union_seconds": round(_interval_union_seconds(command_intervals), 3),
        },
        "window": {
            "start": start.isoformat(),
            "cutoff": cutoff.isoformat(),
            "observed_end": observed_end.isoformat(),
            "duration_seconds": round((observed_end - start).total_seconds(), 3),
        },
        "totals": {
            "raw_usage_records": raw_total.rollouts,
            "raw_input_tokens": raw_total.input_tokens,
            "raw_cached_input_tokens": raw_total.cached_input_tokens,
            "raw_output_tokens": raw_total.output_tokens,
            "own_usage_records": own_total.rollouts,
            "own_input_tokens": own_total.input_tokens,
            "own_cached_input_tokens": own_total.cached_input_tokens,
            "own_output_tokens": own_total.output_tokens,
            "inherited_usage_records": inherited_total.rollouts,
            "inherited_input_tokens": inherited_total.input_tokens,
            "inherited_cached_input_tokens": inherited_total.cached_input_tokens,
            "inherited_output_tokens": inherited_total.output_tokens,
            "tool_invocations": sum(len(row.tool_call_ids) for row in rows),
            "inherited_tool_events": sum(row.inherited_tool_events for row in rows),
            "repeated_tool_deliveries": sum(row.repeated_tool_deliveries for row in rows),
            "wait_invocations": sum(len(row.wait_call_ids) for row in rows),
            "wait_union_seconds": round(_interval_union_seconds(all_wait_intervals), 3),
            "compaction_markers": sum(row.compaction_markers for row in rows),
            "compaction_duration_seconds": None,
            "counter_resets": sum(row.counter_resets for row in rows),
        },
        "agents": [
            {
                "agent": row.agent,
                "sessions": row.sessions,
                "raw_usage_records": row.raw_usage.rollouts + row.unmeasured_token_events,
                "raw_input_tokens": row.raw_usage.input_tokens,
                "raw_cached_input_tokens": row.raw_usage.cached_input_tokens,
                "raw_output_tokens": row.raw_usage.output_tokens,
                "own_usage_records": row.own_usage.rollouts,
                "own_input_tokens": row.own_usage.input_tokens,
                "own_cached_input_tokens": row.own_usage.cached_input_tokens,
                "own_output_tokens": row.own_usage.output_tokens,
                "inherited_usage_records": row.inherited_usage.rollouts,
                "inherited_input_tokens": row.inherited_usage.input_tokens,
                "inherited_cached_input_tokens": row.inherited_usage.cached_input_tokens,
                "inherited_output_tokens": row.inherited_usage.output_tokens,
                "possible_inherited_token_events": row.possible_inherited_token_events,
                "repeated_token_deliveries": row.repeated_token_deliveries,
                "ambiguous_token_repeats": row.ambiguous_token_repeats,
                "tool_invocations": len(row.tool_call_ids),
                "inherited_tool_events": row.inherited_tool_events,
                "repeated_tool_deliveries": row.repeated_tool_deliveries,
                "unattributed_tool_events": row.unattributed_tool_events,
                "wait_invocations": len(row.wait_call_ids),
                "wait_union_seconds": round(_interval_union_seconds(row.wait_intervals), 3),
                "unresolved_waits": row.unresolved_waits,
                "compaction_markers": row.compaction_markers,
                "compaction_duration_seconds": None,
                "counter_resets": row.counter_resets,
            }
            for row in rows
        ],
        "warnings": sorted(set(warnings).union(metadata_warnings)),
    }


def profile_markdown(profile: dict[str, Any]) -> str:
    window = profile["window"]
    totals = profile["totals"]
    lines = [
        "# Local deployment profile",
        "",
        f"Observed duration: {window['duration_seconds']:.3f} seconds.",
        "Input totals: {:,} raw; {:,} own; {:,} inherited.".format(
            totals["raw_input_tokens"],
            totals["own_input_tokens"],
            totals["inherited_input_tokens"],
        ),
        "Input includes cached input; cached input is shown as a subset.",
        f"Wait intervals (overlap-aware union): {totals['wait_union_seconds']:.3f} seconds.",
        "Compaction duration: unavailable unless the journal contains paired interval records.",
        "",
        "| Agent | Sessions | Own usage records | Inherited records | Raw input | Inherited input | Own input | Cached input | Own output | Tool calls | Inherited tool events | Repeat tool deliveries | Wait union (s) | Compactions | Counter resets |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in profile["agents"]:
        lines.append(
            "| {} | {:,} | {:,} | {:,} | {:,} | {:,} | {:,} | {:,} | {:,} | {:,} | {:,} | {:,} | {:.3f} | {:,} | {:,} |".format(
                row["agent"],
                row["sessions"],
                row["own_usage_records"],
                row["inherited_usage_records"],
                row["raw_input_tokens"],
                row["inherited_input_tokens"],
                row["own_input_tokens"],
                row["own_cached_input_tokens"],
                row["own_output_tokens"],
                row["tool_invocations"],
                row["inherited_tool_events"],
                row["repeated_tool_deliveries"],
                row["wait_union_seconds"],
                row["compaction_markers"],
                row["counter_resets"],
            )
        )
    if profile["warnings"]:
        lines.extend(["", "Limitations:"])
        lines.extend(f"- {warning}" for warning in profile["warnings"])
    lines.extend(["", profile["measurement_scope"]])
    return "\n".join(lines)


def markdown(rows: list[Row]) -> str:
    lines = [
        "| Agent | Quantity | Rollouts | Cached input | Input | Output |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        lines.append(
            "| {} | {:,} | {:,} | {:,} | {:,} | {:,} |".format(
                row.agent,
                row.quantity,
                row.usage.rollouts,
                row.usage.cached_input_tokens,
                row.usage.input_tokens,
                row.usage.output_tokens,
            )
        )
    return "\n".join(lines)


def json_output(
    deployment_id: str,
    root: Session,
    start: datetime,
    end: datetime,
    rows: list[Row],
    warnings: list[str],
) -> str:
    payload = {
        "schema_version": 1,
        "deployment_id": deployment_id,
        "root_session_id": root.session_id,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "rows": [
            {
                "agent": row.agent,
                "quantity": row.quantity,
                "rollouts": row.usage.rollouts,
                "cached_input_tokens": row.usage.cached_input_tokens,
                "input_tokens": row.usage.input_tokens,
                "output_tokens": row.usage.output_tokens,
            }
            for row in rows
        ],
        "warnings": sorted(set(warnings)),
    }
    return json.dumps(payload, indent=2, sort_keys=True)


def write_profile(path: Path, profile: dict[str, Any]) -> None:
    if not path.is_absolute() or path.is_symlink():
        raise ReportError("profile output must be a new absolute path outside Git repositories")
    path = path.resolve()
    if any((parent / ".git").exists() for parent in path.parents):
        raise ReportError("profile output must be outside Git repositories")
    try:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(profile, stream, indent=2, sort_keys=True)
            stream.write("\n")
    except OSError as error:
        raise ReportError(f"cannot create profile output: {error}") from error


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--deployment-id", required=True)
    result.add_argument(
        "--sessions-root",
        type=Path,
        default=Path.home() / ".codex" / "sessions",
    )
    result.add_argument("--caller-session-id")
    result.add_argument("--root-session-id")
    result.add_argument("--start-time")
    result.add_argument("--end-time")
    result.add_argument("--format", choices=("markdown", "json"), default="markdown")
    result.add_argument(
        "--profile",
        action="store_true",
        help="report local token, tool, wait, compaction, and replay metadata",
    )
    result.add_argument("--profile-output", type=Path, help="write an aggregate JSON profile to a new absolute path outside Git repositories")
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if not DEPLOYMENT_ID.fullmatch(args.deployment_id):
            raise ReportError(
                f"invalid deployment ID {args.deployment_id!r}; expected "
                "[a-z0-9][a-z0-9_-]{0,63}"
            )
        if (args.root_session_id is None) != (args.start_time is None):
            raise ReportError("--root-session-id and --start-time must be used together")
        warnings: list[str] = []
        caller_id = None if args.root_session_id else (
            args.caller_session_id or os.environ.get("CODEX_THREAD_ID")
        )
        if not args.root_session_id and not caller_id:
            raise ReportError("CODEX_THREAD_ID is unavailable; pass --caller-session-id")
        index = build_index(args.sessions_root.expanduser().resolve(), warnings,
                            root_id=args.root_session_id, caller_id=caller_id)
        end = (
            parse_time(args.end_time, field="end time")
            if args.end_time
            else datetime.now(timezone.utc)
        )
        if args.root_session_id:
            root = index.get(args.root_session_id)
            if root is None:
                raise ReportError(f"root session was not found: {args.root_session_id}")
            start = parse_time(args.start_time, field="start time")
        else:
            caller = index.get(caller_id)
            if caller is None:
                raise ReportError(f"caller session was not found: {caller_id}")
            if caller.parent_id is None or caller.role != "archivist":
                raise ReportError("the caller is not a spawned Archivist session")
            root = index.get(caller.parent_id)
            if root is None:
                raise ReportError(
                    f"parent main-agent session is missing: {caller.parent_id}"
                )
            start = find_boundary(root, args.deployment_id, warnings)
        if start > end:
            raise ReportError("deployment start is after report cutoff")
        if args.profile and args.profile_output is not None:
            raise ReportError("--profile and --profile-output cannot be combined")
        if args.profile:
            profile = profile_deployment(root, index, start, end, warnings)
            profile["deployment_id"] = args.deployment_id
            if args.format == "json":
                print(json.dumps(profile, indent=2, sort_keys=True))
            else:
                print(profile_markdown(profile))
            return 0
        usage_by_session = None
        profile = None
        if args.profile_output is not None:
            usage_by_session = {}
            profile = profile_deployment(root, index, start, end, warnings, usage_by_session)
            profile["deployment_id"] = args.deployment_id
        rows = compile_rows(root, index, start, end, warnings, usage_by_session)
        if profile is not None:
            write_profile(args.profile_output, profile)
        if args.format == "json":
            print(json_output(args.deployment_id, root, start, end, rows, warnings))
        else:
            print(markdown(rows))
            for warning in sorted(set(warnings)):
                print(f"Warning: {warning}", file=sys.stderr)
        return 0
    except ReportError as error:
        print(f"deployment-token-report: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
