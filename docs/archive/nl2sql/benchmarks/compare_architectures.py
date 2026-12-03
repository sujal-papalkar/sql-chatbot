"""Compare completed synthetic NL2SQL reports without opening any database."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import mean


def load_report(path: Path) -> dict:
    with path.open(encoding="utf-8") as source:
        report = json.load(source)
    if not report["golden"]:
        raise ValueError(f"No golden cases in {path.name}")
    return report


def compare(baseline: dict, experiment: dict) -> dict:
    previous = {row["id"]: row for row in baseline["golden"]}
    current = {row["id"]: row for row in experiment["golden"]}
    if set(previous) != set(current) or baseline["database"] != experiment["database"]:
        raise ValueError("Comparison requires the same case IDs and synthetic fixture.")
    transitions = Counter(
        f'{previous[case]["status"]}_to_{current[case]["status"]}' for case in current
    )
    stages = Counter(
        stage["stage"]
        for row in experiment["golden"]
        for stage in row.get("stage_events", [])
        if stage["stage"].startswith("supervisor_")
    )
    timings = defaultdict(list)
    for row in experiment["golden"]:
        for step, duration in row.get("trace", {}).get("step_timings_ms", {}).items():
            timings[step].append(duration)
    return {
        "experiment_recorded_step_latency_ms": {
            step: {"samples": len(values), "avg": round(mean(values), 2)}
            for step, values in sorted(timings.items())
        },
        "baseline": baseline["golden_summary"],
        "experiment": experiment["golden_summary"],
        "case_transitions": dict(transitions),
        "experiment_historical_replay": experiment["replay_summary"],
        "experiment_supervisor_stage_events": dict(stages),
        "regressed_case_ids": sorted(
            case for case in current
            if previous[case]["status"] == "PASS" and current[case]["status"] == "FAIL"
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("experiment", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(load_report(args.baseline), load_report(args.experiment)), indent=2))
