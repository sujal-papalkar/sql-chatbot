import hashlib
import json
from collections import Counter
import time
import uuid
from typing import Literal

import sqlglot
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlglot import exp

from app.catalog.builder import build_catalog
from app.catalog.retrieval import _ensure_cache_loaded, invalidate_retrieval_cache
from app.catalog.snapshot import get_catalog_version
from app.conversation.repo import ConversationRepo
from app.core.auth import CurrentUser, require_admin
from app.core.config import settings
from app.core.db import get_pool, run_readonly_query
from app.llm.client import llm_client
from app.sql.generator import sql_lru_cache
from app.sql.guard import validate_and_rewrite_sql

router = APIRouter(tags=["Admin & Health"])

_health_llm_cache: tuple[float, bool] = (0.0, False)


@router.post("/api/admin/catalog/rebuild")
async def rebuild_catalog(
    compute_embeddings: bool = True,
    _: CurrentUser = Depends(require_admin),
):
    stats = await build_catalog(compute_embeddings=compute_embeddings)
    invalidate_retrieval_cache()
    sql_lru_cache.clear()
    return {"status": "ok", **stats}


@router.get("/api/admin/metrics")
async def admin_metrics(_: CurrentUser = Depends(require_admin)):
    repo = ConversationRepo()
    return await repo.get_system_metrics()


@router.get("/api/admin/turns/{turn_id}/trace")
async def admin_turn_trace(turn_id: uuid.UUID, _: CurrentUser = Depends(require_admin)):
    repo = ConversationRepo()
    trace = await repo.get_turn_trace(turn_id)
    if trace is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Turn not found")
    return trace


def _result_multiset(rows: list[dict]) -> Counter:
    return Counter(json.dumps(row, sort_keys=True, default=str) for row in rows)


class FeedbackVerifyRequest(BaseModel):
    action: Literal["approve", "reject"]
    corrected_sql: str | None = None
    reference_sql: str | None = None


@router.get("/api/admin/feedback")
async def list_feedback(
    review_status: Literal["pending", "approved", "rejected"] = "pending",
    limit: int = 50,
    _: CurrentUser = Depends(require_admin),
):
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT f.id, f.turn_id, f.user_id, f.rating, f.comment_tokenized,
                   f.review_status, f.reviewed_by, f.reviewed_at, f.corrected_sql,
                   f.promoted_example_id, f.created_at,
                   t.standalone_question, tr.sql AS generated_sql
            FROM chatbot.feedback f
            JOIN chatbot.turns t ON t.id = f.turn_id
            WHERE f.review_status = $1
            ORDER BY f.created_at DESC
            LIMIT $2;
            """,
            review_status,
            max(1, min(limit, 200)),
        )
    return {"items": [dict(r) for r in rows]}


@router.post("/api/admin/feedback/{feedback_id}/verify")
async def verify_feedback(
    feedback_id: uuid.UUID,
    req: FeedbackVerifyRequest,
    reviewer: CurrentUser = Depends(require_admin),
):
    pool = await get_pool()
    async with pool.acquire() as conn:
        fb = await conn.fetchrow(
            """
            SELECT f.id, f.turn_id, t.standalone_question, t.sql->0->>'sql' AS generated_sql
            FROM chatbot.feedback f
            JOIN chatbot.turns t ON t.id = f.turn_id
            WHERE f.id = $1;
            """,
            feedback_id,
        )
        if not fb:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Feedback not found")

        if req.action == "reject":
            await conn.execute(
                """
                UPDATE chatbot.feedback
                SET review_status = 'rejected', reviewed_by = $2, reviewed_at = now()
                WHERE id = $1;
                """,
                feedback_id,
                reviewer.user_id,
            )
            return {"status": "rejected", "feedback_id": str(feedback_id)}

        question = (fb["standalone_question"] or "").strip()
        candidate_sql = (req.corrected_sql or fb["generated_sql"] or "").strip()
        if not question or not candidate_sql or not req.reference_sql:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Approval requires corrected SQL and an independently authored reference query.",
            )

        cache = await _ensure_cache_loaded()
        guard_context = {
            "role": reviewer.role, "catalog_tables": cache.tables,
            "one_to_many_tables": cache.one_to_many_tables, "security_tables": cache.security_tables,
            "allowed_clinic_ids": reviewer.allowed_clinic_ids, "patient_root": cache.patient_root,
            "view_sources": cache.view_sources, "catalog_fks": cache.fks,
        }
        if candidate_sql.strip().rstrip(";") == req.reference_sql.strip().rstrip(";"):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The reference must be independently authored.")
        try:
            safe_sql = validate_and_rewrite_sql(candidate_sql, **guard_context)
            reference = validate_and_rewrite_sql(req.reference_sql, **guard_context)
            columns, rows = await run_readonly_query(safe_sql)
            reference_columns, expected = await run_readonly_query(reference)
        except Exception as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Feedback SQL could not be verified.") from exc
        if (
            columns != reference_columns
            or not rows or len(rows) >= settings.max_rows or len(expected) >= settings.max_rows
            or _result_multiset(rows) != _result_multiset(expected)
        ):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Feedback SQL did not match a nonempty, uncapped reference result.",
            )

        parsed = sqlglot.parse_one(safe_sql, read="postgres")
        cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE) if cte.alias_or_name}
        tables = sorted({
            tbl.name.lower() for tbl in parsed.find_all(exp.Table)
            if tbl.name.lower() not in cte_names and tbl.name.lower() in cache.tables
        })
        # Only share structural examples. The wording is derived from catalog identifiers.
        example_id = None
        reusable = not reviewer.allowed_clinic_ids and not parsed.find(exp.Parameter, exp.Placeholder) and all(
            isinstance(literal.parent, (exp.Limit, exp.Offset)) and literal.is_int
            for literal in parsed.find_all(exp.Literal)
        )
        if reusable and tables:
            operation = "Count or summarize" if parsed.find(exp.AggFunc) else "List records"
            example_question = f"{operation} using {', '.join(table.replace('_', ' ') for table in tables)}"
            text_hash = hashlib.sha256(f"{example_question}\n{safe_sql}".encode("utf-8")).hexdigest()
            example_id = await conn.fetchval(
                "SELECT id FROM chatbot.catalog_examples WHERE text_hash = $1;", text_hash,
            )
            if example_id is None:
                example_id = uuid.uuid4()
                await conn.execute(
                    """
                    INSERT INTO chatbot.catalog_examples (id, question, sql, tables, verified, source, text_hash)
                    VALUES ($1, $2, $3, $4, TRUE, 'feedback_verified', $5);
                    """,
                    example_id, example_question, safe_sql, tables, text_hash,
                )

        await conn.execute(
            """
            UPDATE chatbot.feedback
            SET review_status = 'approved',
                reviewed_by = $2,
                reviewed_at = now(),
                corrected_sql = $3,
                promoted_example_id = $4
            WHERE id = $1;
            """,
            feedback_id,
            reviewer.user_id,
            safe_sql,
            example_id,
        )
    invalidate_retrieval_cache()
    return {"status": "approved", "feedback_id": str(feedback_id), "example_id": str(example_id) if example_id else None, "tables": tables}


@router.get("/api/admin/failures")
async def list_failed_turns(limit: int = 50, _: CurrentUser = Depends(require_admin)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, created_at, intent, latency_ms,
                   CASE WHEN split_part(error, ':', 1) ~ '^[a-z_][a-z_0-9]{2,49}$'
                        THEN split_part(error, ':', 1) ELSE 'internal_error' END AS reason_code
            FROM chatbot.turns
            WHERE role = 'assistant' AND error IS NOT NULL
            ORDER BY created_at DESC LIMIT $1;
            """,
            max(1, min(limit, 200)),
        )
    return {"items": [dict(row) for row in rows]}


@router.get("/health")
async def health():
    global _health_llm_cache
    db_ok = False
    emb_count = 0
    total_tables = 0
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1;")
            db_ok = True
            total_tables = int(
                await conn.fetchval("SELECT COUNT(*) FROM chatbot.catalog_tables;") or 0
            )
            emb_count = int(
                await conn.fetchval("SELECT COUNT(*) FROM chatbot.catalog_tables WHERE embedding IS NOT NULL;") or 0
            )
    except Exception:
        pass

    coverage = round(emb_count / total_tables, 4) if total_tables > 0 else 0.0
    ready = db_ok and (total_tables > 0 and coverage >= settings.embed_min_coverage)

    cat_ver = await get_catalog_version()
    now = time.monotonic()
    if now - _health_llm_cache[0] > settings.health_llm_ping_ttl_seconds:
        llm_ok = await llm_client.ping()
        _health_llm_cache = (now, llm_ok)
    else:
        llm_ok = _health_llm_cache[1]

    return {
        "status": "ok" if ready else "not_ready",
        "ready": ready,
        "db_connected": db_ok,
        "catalog_version": cat_ver,
        "tables_loaded": total_tables,
        "embedding_indexed_tables": emb_count,
        "embedding_coverage": coverage,
        "llm_reachable": llm_ok,
    }
