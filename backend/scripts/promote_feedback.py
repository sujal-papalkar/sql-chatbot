"""
Promotes thumbs-up feedback turns into verified examples in chatbot.catalog_examples
after human review.
Usage:
  python scripts/promote_feedback.py --dry-run
  python scripts/promote_feedback.py --apply
"""
import argparse
import asyncio
import hashlib
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.core.db import get_pool  # noqa: E402


async def promote(apply: bool = False) -> int:
    pool = await get_pool()
    promoted = 0
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT f.id AS feedback_id, t.standalone_question, t.sql, t.tables
            FROM chatbot.feedback f
            JOIN chatbot.turns t ON t.id = f.turn_id
            WHERE f.rating >= 1
              AND t.standalone_question IS NOT NULL
              AND t.sql IS NOT NULL;
            """
        )
        for r in rows:
            sql_list = json.loads(r["sql"]) if isinstance(r["sql"], str) else r["sql"]
            if not sql_list or not isinstance(sql_list, list):
                continue
            sql_text = sql_list[0].get("sql", "")
            q_text = r["standalone_question"]
            if not sql_text or not q_text:
                continue
            ex_hash = hashlib.sha256(f"{q_text}::{sql_text}".encode("utf-8")).hexdigest()[:16]
            exists = await conn.fetchval("SELECT 1 FROM chatbot.catalog_examples WHERE text_hash = $1;", ex_hash)
            if exists:
                continue
            if apply:
                await conn.execute(
                    """
                    INSERT INTO chatbot.catalog_examples (id, question, sql, tables, verified, source, text_hash)
                    VALUES ($1, $2, $3, $4, TRUE, 'feedback', $5);
                    """,
                    uuid.uuid4(),
                    q_text,
                    sql_text,
                    list(r["tables"] or []),
                    ex_hash,
                )
            else:
                print(f"[DRY-RUN] Would promote: {q_text} -> {sql_text[:80]}...")
            promoted += 1
    print(f"{'Promoted' if apply else 'Eligible'} {promoted} feedback examples.")
    return promoted


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Insert into chatbot.catalog_examples.")
    args = parser.parse_args()
    await promote(apply=args.apply)


if __name__ == "__main__":
    asyncio.run(main())
