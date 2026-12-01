"""
CLI observability script (Fix 9):
Prints retrieved tables (with row counts), final prompt table list, guard rewrites,
executed SQL, row count, and zero-row diagnosis. Supports --sql to skip LLM calls.

Usage:
  python scripts/debug_question.py "Show patients with diabetes" --clinic-ids 1
  python scripts/debug_question.py "Count active patients" --sql "SELECT COUNT(*) FROM patient_master" --clinic-ids 1
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog.prompt_builder import build_schema_prompt  # noqa: E402
from app.catalog.retrieval import _ensure_cache_loaded, retrieve_schema  # noqa: E402
from app.core.auth import CurrentUser  # noqa: E402
from app.core.db import run_readonly_query  # noqa: E402
from app.pipeline import ChatRequest, run_chat_pipeline  # noqa: E402
from app.sql.guard import validate_and_rewrite_sql  # noqa: E402
from app.sql.verifier import verify_and_maybe_retry  # noqa: E402


async def _debug(question: str, clinic_ids: list[int], raw_sql: str | None) -> None:
    cache = await _ensure_cache_loaded()
    ret = await retrieve_schema(question)
    print("=== RETRIEVED TABLES (with row_count) ===")
    for rt in ret.tables:
        print(f"  {rt.table.table_name:40s} kind={rt.table.kind:12s} rows={rt.table.row_count} score={rt.score:.4f}")

    bp = build_schema_prompt(question, ret, base_to_views=cache.base_to_views)
    print("\n=== PROMPT TABLES ===", bp.included_tables)

    if raw_sql:
        rewrites: list[str] = []
        safe_sql = validate_and_rewrite_sql(
            raw_sql,
            role="doctor",
            catalog_tables=cache.tables,
            one_to_many_tables=cache.one_to_many_tables,
            security_tables=cache.security_tables,
            allowed_clinic_ids=clinic_ids or None,
            patient_root=cache.patient_root,
            base_to_views=cache.base_to_views,
            view_sources=cache.view_sources,
            standalone_question=question,
            rewrites_out=rewrites,
        )
        print("\n=== GUARD REWRITES ===", rewrites)
        print("=== EXECUTED SQL ===\n", safe_sql)
        cols, rows = await run_readonly_query(safe_sql)
        ver = await verify_and_maybe_retry(
            sql=safe_sql,
            columns=cols,
            rows=rows,
            candidate_tables=bp.included_tables,
            catalog_tables=cache.tables,
            view_sources=cache.view_sources,
        )
        print(f"\n=== RESULT === rows={len(ver.rows)}")
        if ver.auto_corrected_note:
            print("Diagnosis:", ver.auto_corrected_note)
        return

    user = CurrentUser(
        user_id="debug_cli",
        role="doctor",
        name="Debug",
        allowed_clinic_ids=clinic_ids,
    )
    resp = await run_chat_pipeline(req=ChatRequest(message=question), user=user)
    print("\n=== RESPONSE ===")
    print("Status:", resp.status)
    print("Answer:", resp.answer)
    for t in resp.tables:
        print("SQL:", t.get("sql"))
        print("Row count:", len(t.get("rows", [])))


def main() -> None:
    parser = argparse.ArgumentParser(description="Debug NL2SQL pipeline retrieval, guard, and zero-row diagnosis.")
    parser.add_argument("question", type=str)
    parser.add_argument("--clinic-ids", type=int, nargs="*", default=[])
    parser.add_argument("--sql", type=str, default=None, help="Bypass LLM and run guard+executor+verifier on this SQL.")
    args = parser.parse_args()
    asyncio.run(_debug(args.question, args.clinic_ids, args.sql))


if __name__ == "__main__":
    main()
