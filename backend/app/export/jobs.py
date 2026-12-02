"""
Background export jobs backed by chatbot.export_jobs.
Enforces user ownership, builds download URLs from PUBLIC_BASE_URL,
and cleans up expired files (> 1 hour).
"""
from __future__ import annotations

import os
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.auth import conversation_scope_matches
from app.core.config import settings
from app.core.db import get_pool
from app.export.excel import generate_excel_file
from app.export.pdf import generate_pdf_file
from app.export.word import generate_word_file

REPORTS_DIR = Path(__file__).resolve().parent.parent.parent / "tmp_reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def cleanup_expired_reports(max_age_seconds: int | None = None) -> None:
    ttl = settings.export_file_ttl_seconds if max_age_seconds is None else max_age_seconds
    now = time.time()
    for p in REPORTS_DIR.iterdir():
        if p.is_file() and (now - p.stat().st_mtime) > ttl:
            try:
                p.unlink()
            except Exception:
                pass


async def create_export_job(
    *,
    user_id: str,
    conversation_id: uuid.UUID,
    turn_id: uuid.UUID,
    fmt: str,
) -> uuid.UUID:
    job_id = uuid.uuid4()
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO chatbot.export_jobs (id, user_id, conversation_id, turn_id, format, status)
            VALUES ($1, $2, $3, $4, $5, 'pending');
            """,
            job_id,
            str(user_id),
            conversation_id,
            turn_id,
            fmt.lower(),
        )
    return job_id


async def run_export_job_task(
    *,
    job_id: uuid.UUID,
    tables_data: list[dict[str, Any]],
    fmt: str,
) -> None:
    cleanup_expired_reports()
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE chatbot.export_jobs SET status = 'running' WHERE id = $1;",
            job_id,
        )
    try:
        fmt_l = fmt.lower()
        if fmt_l == "excel":
            res = await generate_excel_file(tables_data)
        elif fmt_l == "word":
            res = await generate_word_file(tables_data)
        else:
            res = await generate_pdf_file(tables_data)

        filepath = Path(res["filepath"])
        doc_name = res.get("document_name") or filepath.name
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE chatbot.export_jobs
                SET status = 'done', file_path = $2, file_name = $3, finished_at = $4
                WHERE id = $1;
                """,
                job_id,
                str(filepath),
                doc_name,
                datetime.now(timezone.utc),
            )
    except Exception as exc:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE chatbot.export_jobs
                SET status = 'failed', error = $2, finished_at = $3
                WHERE id = $1;
                """,
                job_id,
                str(exc)[:500],
                datetime.now(timezone.utc),
            )


async def get_export_job(
    job_id: uuid.UUID, user_id: str, *, role: str | None = None, allowed_clinic_ids: list[int] | None = None,
) -> dict[str, Any] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT e.id, e.user_id, e.conversation_id, e.turn_id, e.format, e.status, e.file_path,
                   e.file_name, e.error, e.created_at, e.finished_at, c.authorized_clinic_ids, c.role
            FROM chatbot.export_jobs e JOIN chatbot.conversations c ON c.id = e.conversation_id
            WHERE e.id = $1;
            """,
            job_id,
        )
    if row is None:
        return None
    if str(row["user_id"]) != str(user_id) or (
        role is not None and (
            str(row["role"]).lower().replace("_", "") != role.lower().replace("_", "")
            or not conversation_scope_matches(row["authorized_clinic_ids"], allowed_clinic_ids)
        )
    ):
        raise PermissionError("Export job does not belong to the authenticated user.")

    data = dict(row)
    if data["status"] == "done" and data.get("file_path"):
        fname = Path(data["file_path"]).name
        encoded = urllib.parse.quote(data.get("file_name") or fname)
        base = settings.public_base_url.rstrip("/")
        data["download_url"] = f"{base}/api/files/download/{job_id}?name={encoded}"
    else:
        data["download_url"] = None
    return data
