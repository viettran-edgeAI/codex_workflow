#!/usr/bin/env python3
"""Measure local reporter overhead on a generated, replay-bearing fixture."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time


REPORTER = (
    Path(__file__).resolve().parents[1]
    / "codex_workflow/skills/deployment-token-report/scripts/report_tokens.py"
)
START = "2026-01-01T00:00:00Z"
END = "2026-01-01T00:00:05Z"


def fixture(directory: Path) -> None:
    def token(second: int, count: int, event_id: str) -> dict:
        return {
            "timestamp": f"2026-01-01T00:00:0{second}Z",
            "type": "event_msg",
            "event_id": event_id,
            "payload": {
                "type": "token_count",
                "info": {"last_token_usage": {
                    "input_tokens": count,
                    "cached_input_tokens": count // 2,
                    "output_tokens": 1,
                }},
            },
        }

    parent = token(0, 100, "parent-event")
    for second, (role, own) in enumerate(
        (("main", 100), ("worker", 30), ("archivist", 20))
    ):
        meta = {"id": role, "timestamp": f"2026-01-01T00:00:0{second}Z"}
        records = []
        if second:
            meta["source"] = {"subagent": {"thread_spawn": {
                "parent_thread_id": "main", "agent_role": role, "agent_path": role,
            }}}
            records.extend((parent, token(second, own, f"{role}-event")))
        else:
            records.append(parent)
        records.insert(0, {"type": "session_meta", "payload": meta})
        (directory / f"{role}.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )


def benchmark(runs: int) -> dict:
    if runs < 1:
        raise ValueError("runs must be positive")
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        fixture(directory)
        command = [
            sys.executable, "-I", "-B", str(REPORTER), "--deployment-id", "fixture",
            "--sessions-root", str(directory), "--root-session-id", "main",
            "--start-time", START, "--end-time", END, "--format", "json",
        ]
        raw = sum(
            record["payload"]["info"]["last_token_usage"]["input_tokens"]
            for path in directory.glob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()
            if (record := json.loads(line)).get("type") == "event_msg"
        )
        timings = {"table": [], "profile": []}
        for _ in range(runs):
            for mode in timings:
                start = time.perf_counter()
                completed = subprocess.run(
                    [*command, *(["--profile"] if mode == "profile" else [])],
                    check=True, capture_output=True, text=True, timeout=30,
                )
                timings[mode].append((time.perf_counter() - start) * 1000)
                result = json.loads(completed.stdout)
                if mode == "table":
                    own = sum(row["input_tokens"] for row in result["rows"])
                    if own != 150:
                        raise RuntimeError("unexpected attributed table total")
                elif (result["totals"]["raw_input_tokens"] != raw or
                      result["totals"]["own_input_tokens"] != 150 or raw != 350):
                    raise RuntimeError("unexpected synthetic profile totals")
        return {
            "scope": "Synthetic local journal processing; no billing or quota measurement.",
            "runs": runs,
            "raw_input": raw,
            "attributed_input": own,
            "median_ms": {
                mode: round(statistics.median(samples), 2)
                for mode, samples in timings.items()
            },
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    print(json.dumps(benchmark(args.runs), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
