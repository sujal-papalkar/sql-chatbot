"""Replay approved structural SQL regressions on an isolated synthetic database."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.catalog.retrieval import _ensure_cache_loaded
from app.core.config import settings
from app.core.db import get_pool, run_readonly_query
from app.learning.verification import result_multiset
from app.sql.guard import validate_and_rewrite_sql


async def run(database: str) -> int:
    if not re.fullmatch(r"rasayu_nlq_eval_[a-f0-9]{8}", database):
        raise ValueError("A dedicated synthetic fixture database is required.")
    settings.db_name = database
    cache = await _ensure_cache_loaded()
    pool = await get_pool()
    async with pool.acquire() as conn:
        entries = await conn.fetch(
            """
            SELECT r.example_id, r.candidate_sql, r.reference_sql
            FROM chatbot.verified_sql_regressions r
            JOIN chatbot.catalog_examples e ON e.id = r.example_id
            WHERE e.verified AND r.catalog_version = $1
            ORDER BY r.created_at, r.example_id
            """,
            cache.version,
        )
    guard = {
        "role": "super_admin", "catalog_tables": cache.tables, "catalog_fks": cache.fks,
        "one_to_many_tables": cache.one_to_many_tables, "security_tables": cache.security_tables,
        "patient_root": cache.patient_root, "view_sources": cache.view_sources,
    }
    results = []
    for entry in entries:
        try:
            candidate = validate_and_rewrite_sql(entry["candidate_sql"], **guard)
            reference = validate_and_rewrite_sql(entry["reference_sql"], **guard)
            columns, actual = await run_readonly_query(candidate)
            expected_columns, expected = await run_readonly_query(reference)
            if not expected or len(expected) >= settings.max_rows or len(actual) >= settings.max_rows:
                status = "unscored"
            else:
                matches = columns == expected_columns and result_multiset(actual) == result_multiset(expected)
                status = "pass" if matches else "fail"
        except Exception:
            status = "error"
        results.append({"id": str(entry["example_id"]), "status": status})
    print(json.dumps({"catalog_version": cache.version, "cases": results}))
    if not results or any(result["status"] == "unscored" for result in results):
        return 2
    return int(any(result["status"] != "pass" for result in results))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    raise SystemExit(asyncio.run(run(parser.parse_args().database)))
