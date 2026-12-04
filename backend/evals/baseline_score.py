"""Score the chat pipeline against evals/golden_baseline.yaml.

Expected results are recomputed from each case's expected_sql at run time. Patient
identities are compared in memory only; the report holds verdicts, counts and SQL.

Usage (from backend, test data only; this makes live LLM calls):
  python evals/baseline_score.py --out evals/baseline_report.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.core.auth import CurrentUser  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.db import run_readonly_query  # noqa: E402
from app.pipeline import ChatRequest, run_chat_pipeline  # noqa: E402

# Result columns that identify a patient, in order of preference.
_IDENTITY_COLUMNS = ("patient_id", "rcc_no", "patient_name", "id")


def _norm(value: Any) -> str:
    if value is None or str(value).strip() == "":
        return "not recorded"
    if isinstance(value, (int, float, Decimal)) and float(value).is_integer():
        return str(int(value))
    return " ".join(str(value).split()).casefold()


def _rows(tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for table in tables for row in table.get("rows", [])]


def score_scalar(tables: list[dict[str, Any]], expected: int) -> tuple[str, str]:
    rows = _rows(tables)
    if len(tables) != 1 or len(rows) != 1:
        return "wrong", f"expected one count, got {len(tables)} tables and {len(rows)} rows"
    numbers = [v for v in rows[0].values() if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)]
    if len(numbers) != 1:
        return "unverifiable", "the result does not have exactly one numeric column"
    verdict = "correct" if int(numbers[0]) == expected else "wrong"
    return verdict, f"expected {expected}, got {int(numbers[0])}"


def score_patient_set(
    tables: list[dict[str, Any]], expected_ids: set[int], identities: dict[str, dict[str, int]],
) -> tuple[str, str]:
    """`identities` maps a column name to {normalised value: patient id}."""
    rows = _rows(tables)
    if not rows:
        verdict = "correct" if not expected_ids else "wrong"
        return verdict, f"expected {len(expected_ids)} patients, got 0"
    found: set[int] = set()
    for row in rows:
        keys = {key.casefold(): key for key in row}
        column = next((name for name in _IDENTITY_COLUMNS if name in keys), None)
        if column is None:
            return "unverifiable", f"no patient identifier among columns {sorted(keys)}"
        value = _norm(row[keys[column]])
        if column in ("patient_id", "id"):
            if not value.isdigit():
                return "unverifiable", f"column {column} is not a patient id"
            found.add(int(value))
        elif value in identities.get(column, {}):
            found.add(identities[column][value])
        else:
            return "unverifiable", f"a {column} value could not be matched to one patient"
    verdict = "correct" if found == expected_ids else "wrong"
    return verdict, (f"expected {len(expected_ids)} patients, got {len(found)}; "
                     f"missing {len(expected_ids - found)}, extra {len(found - expected_ids)}")


def score_grouped(tables: list[dict[str, Any]], expected: list[dict[str, Any]]) -> tuple[str, str]:
    def shape(rows: list[dict[str, Any]]) -> Counter:
        return Counter(tuple(sorted(_norm(v) for v in row.values())) for row in rows)

    got = _rows(tables)
    verdict = "correct" if shape(got) == shape(expected) else "wrong"
    return verdict, f"expected {len(expected)} groups, got {len(got)}"


async def _identity_maps() -> dict[str, dict[str, int]]:
    _, rows = await run_readonly_query(
        "SELECT patient_id, rcc_no, patient_name FROM v_patient_summary", check_explain=False,
    )
    maps: dict[str, dict[str, int]] = {}
    for column in ("rcc_no", "patient_name"):
        values = Counter(_norm(row[column]) for row in rows)
        # Ambiguous values cannot identify a patient.
        maps[column] = {_norm(row[column]): row["patient_id"] for row in rows if values[_norm(row[column])] == 1}
    return maps


async def _score_case(case: dict[str, Any], user: CurrentUser, identities: dict[str, dict[str, int]]) -> dict[str, Any]:
    response = await run_chat_pipeline(req=ChatRequest(message=case["question"]), user=user)
    record = {
        "id": case["id"], "category": case["category"], "question": case["question"],
        "status": response.status, "reason_code": response.reason_code, "elapsed_ms": response.elapsed_ms,
        "over_time_limit": response.elapsed_ms > settings.chat_timeout_seconds * 1000,
        "sql": [table.get("sql") for table in response.tables],
        "expects_empty": False,
    }
    if case["compare"] == "status_only":
        matched = response.status == case["expected_status"] and response.reason_code == case.get("expected_reason_code")
        record.update(verdict="correct" if matched else "wrong", detail="status check")
        return record

    _, expected_rows = await run_readonly_query(case["expected_sql"], check_explain=False)
    if case["compare"] == "scalar":
        expected_value = int(next(iter(expected_rows[0].values())))
        record["expects_empty"] = expected_value == 0
    else:
        record["expects_empty"] = not expected_rows

    if response.status != "ok":
        record.update(verdict="unanswered", detail=response.answer[:200])
        return record
    if not response.tables:
        record.update(verdict="unverifiable", detail="answered without a result table")
        return record

    if case["compare"] == "scalar":
        verdict, detail = score_scalar(response.tables, expected_value)
    elif case["compare"] == "patient_set":
        verdict, detail = score_patient_set(
            response.tables, {row["patient_id"] for row in expected_rows}, identities,
        )
    else:
        verdict, detail = score_grouped(response.tables, expected_rows)
    record.update(verdict=verdict, detail=detail)
    return record


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--golden", default=str(BACKEND / "evals" / "golden_baseline.yaml"))
    parser.add_argument("--out", default=str(BACKEND / "evals" / "baseline_report.json"))
    args = parser.parse_args()

    cases = yaml.safe_load(Path(args.golden).read_text(encoding="utf-8"))
    user = CurrentUser(user_id="baseline_eval", role="doctor", name="Eval", allowed_clinic_ids=[1, 2])
    identities = await _identity_maps()
    results = []
    for case in cases:
        record = await _score_case(case, user, identities)
        results.append(record)
        print(f"RESULT {record['id']} {record['verdict']} {record['status']} {record['elapsed_ms']}ms {record['detail'][:150]}", flush=True)

    summary = {
        "models": {"intent": settings.intent_model, "sql": settings.sql_model, "repair": settings.repair_model},
        "total": len(results),
        "verdicts": dict(Counter(r["verdict"] for r in results)),
        "correct_with_nonempty_expectation": sum(r["verdict"] == "correct" and not r["expects_empty"] for r in results),
        "nonempty_total": sum(not r["expects_empty"] for r in results),
        "over_time_limit": sum(r["over_time_limit"] for r in results),
        "average_ms": sum(r["elapsed_ms"] for r in results) // max(len(results), 1),
    }
    Path(args.out).write_text(json.dumps({"summary": summary, "results": results}, indent=1), encoding="utf-8")
    print("SUMMARY", json.dumps(summary), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
