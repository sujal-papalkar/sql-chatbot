import asyncio
import os
import json as _json
import logging
from typing import Optional

import asyncpg

from app.core.config import settings

logger = logging.getLogger("sql_chatbot.db")
_pool: Optional[asyncpg.Pool] = None
_ro_pool: Optional[asyncpg.Pool] = None


def _search_path() -> str:
    return ", ".join(s.strip() for s in settings.db_schemas.split(",") if s.strip())


async def get_pool() -> asyncpg.Pool:
    """App/admin pool for chatbot schema (conversations, catalog, vault, metrics)."""
    global _pool
    current_loop = asyncio.get_running_loop()
    if _pool is not None and (_pool._loop.is_closed() or _pool._loop is not current_loop):
        _pool = None

    if _pool is None:
        _pool = await asyncpg.create_pool(
            host=settings.db_host,
            port=settings.db_port,
            user=settings.db_user,
            password=settings.db_password,
            database=settings.db_name,
            min_size=2,
            max_size=10,
            command_timeout=settings.query_timeout_seconds,
            server_settings={"search_path": f"chatbot, {_search_path()}"},
        )
    return _pool


async def get_readonly_pool() -> asyncpg.Pool:
    """Dedicated read-only pool used exclusively for executing LLM-generated SQL."""
    global _ro_pool
    current_loop = asyncio.get_running_loop()
    if _ro_pool is not None and (_ro_pool._loop.is_closed() or _ro_pool._loop is not current_loop):
        _ro_pool = None

    if _ro_pool is None:
        ro_user = settings.db_readonly_user or settings.db_user
        ro_pass = settings.db_readonly_password if settings.db_readonly_user else settings.db_password
        try:
            _ro_pool = await asyncpg.create_pool(
                host=settings.db_host,
                port=settings.db_port,
                user=ro_user,
                password=ro_pass,
                database=settings.db_name,
                min_size=1,
                max_size=10,
                command_timeout=settings.query_timeout_seconds,
                server_settings={"search_path": _search_path(), "statement_timeout": "10s"},
            )
        except Exception as exc:
            # Never run LLM-generated SQL on the privileged app pool. In dev the fallback
            # must be requested explicitly with ALLOW_PRIVILEGED_SQL_IN_DEV=true.
            allow = os.environ.get("ALLOW_PRIVILEGED_SQL_IN_DEV", "").lower() in {"1", "true", "yes"}
            if settings.app_env.lower() != "dev" or not allow:
                raise RuntimeError(
                    f"Read-only role '{ro_user}' is unavailable ({exc}). Create it with "
                    "scripts/create_readonly_role.sql and set DB_READONLY_USER/DB_READONLY_PASSWORD."
                ) from exc
            logger.warning("Read-only role '%s' unavailable (%s); ALLOW_PRIVILEGED_SQL_IN_DEV fallback in use.", ro_user, exc)
            _ro_pool = await get_pool()
    return _ro_pool


async def check_readonly_role_security() -> None:
    """Reject privileged generated-query connections in production."""
    pool = await get_readonly_pool()
    async with pool.acquire() as conn:
        privileges = await conn.fetchrow(
            """
            SELECT r.rolsuper, r.rolbypassrls,
                   EXISTS (
                     SELECT 1 FROM pg_namespace n
                     WHERE n.nspname = 'chatbot' AND has_schema_privilege(current_user, n.oid, 'USAGE')
                   ) AS app_schema_access
            FROM pg_roles r WHERE r.rolname = current_user;
            """
        )
        if settings.app_env.lower() in {"prod", "production"} and (
            not privileges or privileges["rolsuper"] or privileges["rolbypassrls"] or privileges["app_schema_access"]
            or not settings.db_readonly_user or settings.db_readonly_user == settings.db_user
        ):
            raise RuntimeError("The generated-query role must be separate and have no RLS bypass or chatbot schema access.")
        if privileges and privileges["rolsuper"]:
            logger.warning("Read-only pool is currently running as superuser (allowed only in dev).")


async def check_pgvector_production() -> None:
    """Require pgvector extension and vector columns when APP_ENV != 'dev'."""
    if settings.app_env.lower() == "dev":
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        has_ext = bool(await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector');"))
        if not has_ext:
            raise RuntimeError("pgvector extension is required when APP_ENV != 'dev'.")
        vec_cols = await conn.fetch(
            """
            SELECT table_name, udt_name
            FROM information_schema.columns
            WHERE table_schema = 'chatbot'
              AND table_name IN ('catalog_tables', 'catalog_columns', 'catalog_values')
              AND column_name = 'embedding';
            """
        )
        found = {r["table_name"]: r["udt_name"] for r in vec_cols}
        for tbl in ("catalog_tables", "catalog_columns", "catalog_values"):
            if found.get(tbl) != "vector":
                raise RuntimeError(
                    f"chatbot.{tbl}.embedding must be of type 'vector' when APP_ENV != 'dev' (got {found.get(tbl)!r})."
                )


async def close_pool() -> None:
    global _pool, _ro_pool
    if _ro_pool is not None and _ro_pool is not _pool:
        await _ro_pool.close()
    _ro_pool = None
    if _pool is not None:
        await _pool.close()
        _pool = None


async def explain_query_cost(conn: asyncpg.Connection, sql: str, parameters: tuple[str, ...] = ()) -> float:
    """Runs EXPLAIN (FORMAT JSON) and returns total plan cost."""
    row = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {sql}", *parameters)
    plan_data = _json.loads(row) if isinstance(row, str) else row
    if isinstance(plan_data, list) and plan_data:
        return float(plan_data[0].get("Plan", {}).get("Total Cost", 0.0))
    return 0.0


async def run_readonly_query(
    sql: str, check_explain: bool = True, *, parameters: tuple[str, ...] = (),
) -> tuple[list[str], list[dict]]:
    """
    Executes generated SQL through the read-only role inside a READ ONLY transaction
    with statement_timeout, PREPARE dry validation, and EXPLAIN cost check.
    """
    global _ro_pool
    pool = await get_readonly_pool()
    timeout_ms = int(settings.query_timeout_seconds * 1000)

    for attempt in range(2):
        try:
            async with pool.acquire() as conn:
                async with conn.transaction(readonly=True):
                    await conn.execute(f"SET LOCAL statement_timeout = '{timeout_ms}ms';")
                    if check_explain and getattr(settings, "explain_max_cost", 0) > 0:
                        try:
                            async with conn.transaction():
                                cost = await explain_query_cost(conn, sql, parameters) if parameters else await explain_query_cost(conn, sql)
                            if cost > settings.explain_max_cost:
                                raise ValueError(
                                    f"Query plan cost ({cost:.1f}) exceeds allowed limit ({settings.explain_max_cost:.1f}). Please narrow your filters."
                                )
                        except ValueError:
                            raise
                        except Exception as exp_err:
                            logger.debug("EXPLAIN check skipped (savepoint rolled back): %s", exp_err)

                    try:
                        stmt = await conn.prepare(sql)
                        columns = [a.name for a in stmt.get_attributes()]
                        records = await stmt.fetch(*parameters, timeout=settings.query_timeout_seconds)
                        rows = [dict(r) for r in records]
                        return columns, rows
                    except (asyncio.TimeoutError, asyncpg.QueryCanceledError):
                        raise TimeoutError(f"Query exceeded {settings.query_timeout_seconds}s timeout")
        except (asyncpg.InterfaceError, asyncpg.ConnectionDoesNotExistError) as exc:
            if attempt == 0:
                logger.warning("Transient connection error (%s); refreshing readonly pool.", exc)
                if _ro_pool is not None and _ro_pool is not _pool:
                    await _ro_pool.close()
                _ro_pool = None
                pool = await get_readonly_pool()
                continue
            raise
