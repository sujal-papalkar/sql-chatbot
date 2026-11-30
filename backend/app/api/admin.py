import time
import uuid
from fastapi import APIRouter, Depends, HTTPException, status

from app.catalog.builder import build_catalog
from app.catalog.retrieval import invalidate_retrieval_cache
from app.catalog.snapshot import get_catalog_version
from app.conversation.repo import ConversationRepo
from app.core.auth import CurrentUser, require_admin
from app.core.config import settings
from app.core.db import get_pool
from app.llm.client import llm_client
from app.sql.generator import sql_lru_cache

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
