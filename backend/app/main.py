"""
FastAPI Application Factory & Lifespan (< 80 lines).
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import admin, chat, conversations, dev, feedback, files
from app.catalog.builder import reconcile_catalog_schema_periodically, refresh_catalog_values_periodically
from app.core.config import settings, validate_startup_config
from app.core.db import check_pgvector_production, check_readonly_role_security, close_pool, get_pool
from app.core.logger import configure_logging, get_request_id, set_request_id

configure_logging()
_log = logging.getLogger("sql_chatbot.main")


@asynccontextmanager
async def lifespan(_: FastAPI):
    workers = int(os.environ.get("WEB_CONCURRENCY") or os.environ.get("UVICORN_WORKERS") or "1")
    if workers > 1:
        _log.warning(
            "WEB_CONCURRENCY/UVICORN_WORKERS=%d > 1: in-memory rate limiter and retrieval caches "
            "are per-process and assume a single Uvicorn worker.",
            workers,
        )
    validate_startup_config()
    pool = await get_pool()
    await check_readonly_role_security()
    await check_pgvector_production()
    try:
        async with pool.acquire() as conn:
            missing_embeds = await conn.fetchval(
                "SELECT value FROM chatbot.catalog_meta WHERE key = 'tables_without_embeddings';"
            )
            if missing_embeds is not None and int(missing_embeds) > 0:
                _log.warning(
                    "Catalog has %s tables without embeddings; vector retrieval may be degraded.",
                    missing_embeds,
                )
    except Exception:
        pass
    maintenance_tasks = [
        asyncio.create_task(maintenance(interval))
        for maintenance, interval in (
            (refresh_catalog_values_periodically, settings.catalog_value_refresh_seconds),
            (reconcile_catalog_schema_periodically, settings.catalog_schema_refresh_seconds),
        )
        if interval > 0
    ]
    try:
        yield
    finally:
        for task in maintenance_tasks:
            task.cancel()
        for task in maintenance_tasks:
            with suppress(asyncio.CancelledError):
                await task
        await close_pool()


app = FastAPI(title="Clinical NL2SQL Service", version="3.0.0", lifespan=lifespan)

origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    req_id = set_request_id(request.headers.get("X-Request-ID"))
    response = await call_next(request)
    response.headers["X-Request-ID"] = req_id
    return response


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    req_id = get_request_id()
    _log.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"status": "error", "request_id": req_id, "detail": "An unexpected error occurred."},
    )


app.include_router(chat.router)
app.include_router(conversations.router)
app.include_router(admin.router)
app.include_router(feedback.router)
app.include_router(files.router)
# The dev token route returns 404 unless APP_ENV=dev and the caller is on loopback.
app.include_router(dev.router)
