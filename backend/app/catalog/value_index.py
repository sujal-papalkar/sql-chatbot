"""
Master/lookup value index backed by chatbot.catalog_values + pg_trgm similarity.
Used both during hybrid retrieval and during verifier auto-retry.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.core.db import get_pool


@dataclass
class ValueMatch:
    entity_type: str
    value: str
    normalized_value: str
    target_table: str
    target_column: str
    similarity: float


async def search_values(query_text: str, limit: int = 8, min_sim: float = 0.35) -> list[ValueMatch]:
    text = (query_text or "").strip().lower()
    if not text:
        return []
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT entity_type, value, normalized_value, target_table, target_column,
                   GREATEST(
                       similarity(normalized_value, $1),
                       CASE WHEN $1 LIKE '%' || normalized_value || '%' THEN 0.95 ELSE 0.0 END
                   ) AS sim
            FROM chatbot.catalog_values
            WHERE normalized_value % $1
               OR ($1 LIKE '%' || normalized_value || '%' AND length(normalized_value) >= 3)
            ORDER BY sim DESC
            LIMIT $2;
            """,
            text,
            limit,
        )
    return [
        ValueMatch(
            entity_type=r["entity_type"],
            value=r["value"],
            normalized_value=r["normalized_value"],
            target_table=r["target_table"],
            target_column=r["target_column"],
            similarity=float(r["sim"]),
        )
        for r in rows
        if float(r["sim"]) >= min_sim
    ]


async def find_closest_value_for_column(
    raw_value: str,
    target_table: str,
    target_column: str,
    min_sim: float = 0.40,
) -> ValueMatch | None:
    text = (raw_value or "").strip().lower()
    if not text:
        return None
    t_base = target_table.split(".")[-1].lower()
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT entity_type, value, normalized_value, target_table, target_column,
                   GREATEST(similarity(normalized_value, $1), word_similarity($1, normalized_value)) AS sim
            FROM chatbot.catalog_values
            WHERE (lower(target_table) = $2 OR split_part(lower(target_table), '.', 2) = $2)
              AND lower(target_column) = $3
              AND GREATEST(similarity(normalized_value, $1), word_similarity($1, normalized_value)) >= $4
            ORDER BY sim DESC
            LIMIT 1;
            """,
            text,
            t_base,
            target_column.lower(),
            min_sim,
        )
    if not row:
        return None
    return ValueMatch(
        entity_type=row["entity_type"],
        value=row["value"],
        normalized_value=row["normalized_value"],
        target_table=row["target_table"],
        target_column=row["target_column"],
        similarity=float(row["sim"]),
    )
