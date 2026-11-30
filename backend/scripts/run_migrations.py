"""
Idempotent PostgreSQL migration runner for the SQL chatbot service.
Tracks applied SQL files in chatbot.schema_migrations.
"""
import asyncio
import sys
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.core.config import settings  # noqa: E402

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


async def run_migrations() -> list[str]:
    conn = await asyncpg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
    )
    applied_now: list[str] = []
    try:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS chatbot;")
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chatbot.schema_migrations (
                filename TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
        )
        rows = await conn.fetch("SELECT filename FROM chatbot.schema_migrations;")
        already = {r["filename"] for r in rows}

        files = sorted(f for f in MIGRATIONS_DIR.glob("*.sql") if f.name[0].isdigit())
        for f in files:
            if f.name in already:
                continue
            sql = f.read_text(encoding="utf-8")
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute(
                    "INSERT INTO chatbot.schema_migrations (filename) VALUES ($1) ON CONFLICT DO NOTHING;",
                    f.name,
                )
            applied_now.append(f.name)
            print(f"[MIGRATED] {f.name}")
    finally:
        await conn.close()
    return applied_now


if __name__ == "__main__":
    asyncio.run(run_migrations())
