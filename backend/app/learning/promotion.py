"""Verified few-shot example promotion scoped to catalog_version."""
from __future__ import annotations

import hashlib
import uuid
from typing import Any

import sqlglot
from sqlglot import exp


async def promote_verified_example(
    conn: Any,
    *,
    safe_sql: str,
    reference_sql: str,
    tables: list[str],
    catalog_version: str,
    catalog_tables: dict[str, Any],
    allow_promote: bool = True,
) -> uuid.UUID | None:
    """Promote structural, constant-free verified SQL into catalog_examples and verified_sql_regressions."""
    from app.learning.verification import is_constant_free_and_safe

    parsed = sqlglot.parse_one(safe_sql, read="postgres")
    reference_tree = sqlglot.parse_one(reference_sql, read="postgres")
    if not (
        allow_promote
        and tables
        and catalog_version
        and catalog_version != "unbuilt"
        and is_constant_free_and_safe(parsed, reference_tree, catalog_tables)
    ):
        return None

    operation = "Count or summarize" if parsed.find(exp.AggFunc) else "List records"
    example_question = f"{operation} using {', '.join(table.replace('_', ' ') for table in tables)}"
    example_sql = parsed.sql(dialect="postgres", comments=False)
    clean_ref = reference_tree.sql(dialect="postgres", comments=False)
    text_hash = hashlib.sha256(
        f"{catalog_version}\n{example_question}\n{example_sql}".encode("utf-8")
    ).hexdigest()
    example_id = await conn.fetchval(
        """
        WITH example AS (
            INSERT INTO chatbot.catalog_examples (id, question, sql, tables, verified, source, text_hash)
            VALUES ($1, $2, $3, $4, TRUE, 'feedback_verified:' || $5, $6)
            ON CONFLICT (text_hash) WHERE source LIKE 'feedback_verified:%'
            DO UPDATE SET verified = TRUE
            RETURNING id
        ), regression AS (
            INSERT INTO chatbot.verified_sql_regressions
                (example_id, catalog_version, question, candidate_sql, reference_sql)
            SELECT id, $5, $2, $3, $7 FROM example
            ON CONFLICT (example_id) DO NOTHING
        )
        SELECT id FROM example;
        """,
        uuid.uuid4(),
        example_question,
        example_sql,
        tables,
        catalog_version,
        text_hash,
        clean_ref,
    )
    return example_id
