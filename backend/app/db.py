import asyncio
import logging
from typing import Optional

import asyncpg

from app.config import settings

logger = logging.getLogger("sql_chatbot.db")
_pool: Optional[asyncpg.Pool] = None


async def get_pool() -> asyncpg.Pool:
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
            server_settings={"search_path": ", ".join(s.strip() for s in settings.db_schemas.split(","))},
        )
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def explain_query_cost(conn, sql: str) -> float:
    """Runs EXPLAIN (FORMAT JSON) and returns total plan cost."""
    import json as _json
    row = await conn.fetchval(f"EXPLAIN (FORMAT JSON) {sql}")
    plan_data = _json.loads(row) if isinstance(row, str) else row
    if isinstance(plan_data, list) and plan_data:
        return float(plan_data[0].get("Plan", {}).get("Total Cost", 0.0))
    return 0.0


async def run_readonly_query(sql: str, check_explain: bool = True) -> tuple[list[str], list[dict]]:
    pool = await get_pool()

    for attempt in range(2):
        try:
            async with pool.acquire() as conn:
                try:
                    if check_explain and getattr(settings, "explain_max_cost", 0) > 0:
                        try:
                            cost = await explain_query_cost(conn, sql)
                            if cost > settings.explain_max_cost:
                                raise ValueError(
                                    f"Query plan cost ({cost:.1f}) exceeds allowed limit ({settings.explain_max_cost:.1f}). Please narrow your filters."
                                )
                        except ValueError:
                            raise
                        except Exception as exp_err:
                            logger.debug("EXPLAIN check skipped: %s", exp_err)

                    stmt = await conn.prepare(sql)
                    columns = [a.name for a in stmt.get_attributes()]
                    records = await stmt.fetch(timeout=settings.query_timeout_seconds)
                    rows = [dict(r) for r in records]
                    return columns, rows
                except (asyncio.TimeoutError, asyncpg.QueryCanceledError):
                    raise TimeoutError(f"Query exceeded {settings.query_timeout_seconds}s timeout")
        except Exception as exc:
            err_str = str(exc)
            if attempt == 0 and ("connection" in err_str.lower() or "closed" in err_str.lower()):
                global _pool
                if _pool is not None:
                    await _pool.close()
                    _pool = None
                pool = await get_pool()
                continue
            raise
