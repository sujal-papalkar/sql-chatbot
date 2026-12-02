"""
PostgreSQL repository for conversations, turns, turn_results, feedback, and token_usage.
"""
from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from app.conversation.models import ConversationState, PendingAction, Turn
from app.core.auth import conversation_scope_matches
from app.core.config import settings
from app.core.db import get_pool
from app.llm.schemas import CarriedFilters


class ConversationRepo:
    def __init__(self, connection=None):
        self.connection = connection

    @asynccontextmanager
    async def _connection(self):
        if self.connection is not None:
            yield self.connection
            return
        pool = await get_pool()
        async with pool.acquire() as conn:
            yield conn

    @asynccontextmanager
    async def turn_transaction(self, conversation_id: uuid.UUID):
        async with self._connection() as conn:
            async with conn.transaction():
                await conn.fetchval(
                    "SELECT id FROM chatbot.conversations WHERE id = $1 FOR UPDATE;",
                    conversation_id,
                )
                yield ConversationRepo(conn)

    async def get_or_create_conversation(
        self,
        *,
        conversation_id: uuid.UUID | None,
        user_id: str,
        role: str,
        title: str | None = None,
        allowed_clinic_ids: list[int] | None = None,
    ) -> ConversationState:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if conversation_id is not None:
                row = await conn.fetchrow(
                    """
                    SELECT id, user_id, role, title, last_result_turn_id, pending_action, state, authorized_clinic_ids
                    FROM chatbot.conversations
                    WHERE id = $1;
                    """,
                    conversation_id,
                )
                if row is not None:
                    if (
                        str(row["user_id"]) != str(user_id)
                        or str(row["role"]).lower().replace("_", "") != role.lower().replace("_", "")
                        or not conversation_scope_matches(row["authorized_clinic_ids"], allowed_clinic_ids)
                    ):
                        raise PermissionError("Conversation is unavailable under this authorization scope.")
                    return await self._load_state_from_row(conn, row)

            new_id = conversation_id or uuid.uuid4()
            inserted = await conn.fetchval(
                """
                INSERT INTO chatbot.conversations (id, user_id, role, title, state, authorized_clinic_ids)
                VALUES ($1, $2, $3, $4, '{}'::jsonb, $5::int[])
                ON CONFLICT (id) DO NOTHING
                RETURNING id;
                """,
                new_id,
                str(user_id),
                role,
                (title or "New Conversation")[:120],
                sorted(set(allowed_clinic_ids or [])),
            )
            if inserted is None:
                raise PermissionError("Conversation is unavailable under this authorization scope.")
            return ConversationState(
                id=new_id,
                user_id=str(user_id),
                role=role,
                title=title,
            )

    async def _load_state_from_row(self, conn: Any, row: Any) -> ConversationState:
        conv_id = row["id"]
        turn_rows = await conn.fetch(
            """
            SELECT id, conversation_id, idx, role, text_tokenized, intent, standalone_question,
                   sql, tables, filters, row_count, truncated, latency_ms, step_timings,
                   prompt_tokens, completion_tokens, cost_usd, model_versions, snapshot_version,
                   error, created_at
            FROM chatbot.turns
            WHERE conversation_id = $1
            ORDER BY idx DESC
            LIMIT 6;
            """,
            conv_id,
        )
        turns: list[Turn] = []
        for tr in reversed(turn_rows):
            turns.append(
                Turn(
                    id=tr["id"],
                    conversation_id=tr["conversation_id"],
                    idx=tr["idx"],
                    role=tr["role"],
                    text_tokenized=tr["text_tokenized"],
                    intent=tr["intent"],
                    standalone_question=tr["standalone_question"],
                    sql=json.loads(tr["sql"]) if isinstance(tr["sql"], str) else tr["sql"],
                    tables=list(tr["tables"] or []),
                    filters=json.loads(tr["filters"]) if isinstance(tr["filters"], str) else (tr["filters"] or {}),
                    row_count=tr["row_count"] or 0,
                    truncated=bool(tr["truncated"]),
                    latency_ms=tr["latency_ms"] or 0,
                    step_timings=json.loads(tr["step_timings"]) if isinstance(tr["step_timings"], str) else (tr["step_timings"] or {}),
                    prompt_tokens=tr["prompt_tokens"] or 0,
                    completion_tokens=tr["completion_tokens"] or 0,
                    cost_usd=float(tr["cost_usd"] or 0.0),
                    model_versions=json.loads(tr["model_versions"]) if isinstance(tr["model_versions"], str) else (tr["model_versions"] or {}),
                    snapshot_version=tr["snapshot_version"],
                    error=tr["error"],
                    created_at=tr["created_at"],
                )
            )

        raw_pending = row["pending_action"]
        if isinstance(raw_pending, str):
            raw_pending = json.loads(raw_pending)
        pending = PendingAction(**raw_pending) if raw_pending else None

        raw_state = row["state"]
        if isinstance(raw_state, str):
            raw_state = json.loads(raw_state)
        raw_state = raw_state or {}

        return ConversationState(
            id=conv_id,
            user_id=str(row["user_id"]),
            role=row["role"],
            title=row["title"],
            last_result_turn_id=row["last_result_turn_id"],
            pending_action=pending,
            carried_filters=CarriedFilters(**raw_state.get("carried_filters", {})),
            resolved_entities=raw_state.get("resolved_entities", {}),
            turns=turns,
        )

    async def next_turn_idx(self, conversation_id: uuid.UUID) -> int:
        async with self._connection() as conn:
            val = await conn.fetchval(
                "SELECT COALESCE(MAX(idx), -1) + 1 FROM chatbot.turns WHERE conversation_id = $1;",
                conversation_id,
            )
            return int(val or 0)

    async def save_turn(self, turn: Turn) -> None:
        async with self._connection() as conn:
            await conn.execute(
                """
                INSERT INTO chatbot.turns (
                    id, conversation_id, idx, role, text_tokenized, intent, standalone_question,
                    sql, tables, filters, row_count, truncated, latency_ms, step_timings,
                    prompt_tokens, completion_tokens, cost_usd, model_versions, snapshot_version,
                    interpretation, rewrites, warnings, pipeline_trace, error
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7,
                    $8::jsonb, $9, $10::jsonb, $11, $12, $13, $14::jsonb,
                    $15, $16, $17, $18::jsonb, $19,
                    $20, $21::jsonb, $22::jsonb, $23::jsonb, $24
                );
                """,
                turn.id,
                turn.conversation_id,
                turn.idx,
                turn.role,
                turn.text_tokenized,
                turn.intent,
                turn.standalone_question,
                json.dumps(turn.sql, default=str) if turn.sql is not None else None,
                turn.tables,
                json.dumps(turn.filters, default=str),
                turn.row_count,
                turn.truncated,
                turn.latency_ms,
                json.dumps(turn.step_timings),
                turn.prompt_tokens,
                turn.completion_tokens,
                turn.cost_usd,
                json.dumps(turn.model_versions),
                turn.snapshot_version,
                turn.interpretation,
                json.dumps(turn.rewrites),
                json.dumps(turn.warnings),
                json.dumps(turn.pipeline_trace, default=str),
                turn.error,
            )

    async def save_turn_results(self, turn_id: uuid.UUID, tables_data: list[dict[str, Any]]) -> None:
        if not tables_data:
            return
        async with self._connection() as conn:
            async with conn.transaction():
                for idx, tbl in enumerate(tables_data):
                    cols = tbl.get("columns", [])
                    rows = tbl.get("rows", [])
                    await conn.execute(
                        """
                        INSERT INTO chatbot.turn_results (turn_id, table_idx, title, columns, rows, row_count)
                        VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, $6)
                        ON CONFLICT (turn_id, table_idx) DO UPDATE
                        SET title = EXCLUDED.title, columns = EXCLUDED.columns, rows = EXCLUDED.rows, row_count = EXCLUDED.row_count;
                        """,
                        turn_id,
                        idx,
                        tbl.get("title", f"Dataset {idx + 1}"),
                        json.dumps(cols, default=str),
                        json.dumps(rows, default=str),
                        len(rows),
                    )

    async def load_turn_results(self, turn_id: uuid.UUID) -> list[dict[str, Any]]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                """
                SELECT table_idx, title, columns, rows, row_count
                FROM chatbot.turn_results
                WHERE turn_id = $1
                ORDER BY table_idx ASC;
                """,
                turn_id,
            )
        out = []
        for r in rows:
            cols = json.loads(r["columns"]) if isinstance(r["columns"], str) else r["columns"]
            data_rows = json.loads(r["rows"]) if isinstance(r["rows"], str) else r["rows"]
            out.append({"title": r["title"], "columns": cols, "rows": data_rows})
        return out

    async def update_conversation_state(
        self,
        *,
        conversation_id: uuid.UUID,
        last_result_turn_id: uuid.UUID | None = None,
        update_last_result: bool = False,
        pending_action: PendingAction | None = None,
        clear_pending: bool = False,
        carried_filters: CarriedFilters | None = None,
        resolved_entities: dict[str, Any] | None = None,
        title: str | None = None,
    ) -> None:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                "SELECT last_result_turn_id, pending_action, state, title FROM chatbot.conversations WHERE id = $1;",
                conversation_id,
            )
            if not row:
                return
            state_obj = json.loads(row["state"]) if isinstance(row["state"], str) else (row["state"] or {})
            if carried_filters is not None:
                state_obj["carried_filters"] = carried_filters.model_dump()
            if resolved_entities is not None:
                state_obj["resolved_entities"] = resolved_entities

            new_last = last_result_turn_id if update_last_result else row["last_result_turn_id"]
            if clear_pending:
                new_pending = None
            elif pending_action is not None:
                new_pending = pending_action.model_dump(mode="json")
            else:
                raw_p = row["pending_action"]
                new_pending = json.loads(raw_p) if isinstance(raw_p, str) else raw_p

            new_title = title if title else row["title"]
            await conn.execute(
                """
                UPDATE chatbot.conversations
                SET updated_at = $2,
                    last_result_turn_id = $3,
                    pending_action = $4::jsonb,
                    state = $5::jsonb,
                    title = $6
                WHERE id = $1;
                """,
                conversation_id,
                datetime.now(timezone.utc),
                new_last,
                json.dumps(new_pending) if new_pending is not None else None,
                json.dumps(state_obj),
                new_title,
            )

    async def list_conversations(
        self, user_id: str, limit: int = 30, *, role: str | None = None,
        allowed_clinic_ids: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, title, created_at, updated_at, last_result_turn_id
                FROM chatbot.conversations
                WHERE user_id = $1
                  AND ($3::text IS NULL OR (
                    replace(lower(role), '_', '') = $3 AND (
                      authorized_clinic_ids = $4::int[]
                      OR (authorized_clinic_ids IS NULL AND $5::boolean)
                    )
                  ))
                ORDER BY updated_at DESC
                LIMIT $2;
                """,
                str(user_id),
                limit,
                role.lower().replace("_", "") if role is not None else None,
                sorted(set(allowed_clinic_ids or [])),
                not allowed_clinic_ids and settings.app_env.lower() not in {"prod", "production"},
            )
        return [dict(r) for r in rows]

    async def get_conversation_detail(self, conversation_id: uuid.UUID, user_id: str, *, role: str | None = None, allowed_clinic_ids: list[int] | None = None) -> dict[str, Any] | None:
        pool = await get_pool()
        async with pool.acquire() as conn:
            conv = await conn.fetchrow(
                "SELECT id, user_id, role, title, created_at, updated_at, authorized_clinic_ids FROM chatbot.conversations WHERE id = $1;",
                conversation_id,
            )
            if conv is None:
                return None
            if str(conv["user_id"]) != str(user_id) or (
                role is not None and (
                    str(conv["role"]).lower().replace("_", "") != role.lower().replace("_", "")
                    or not conversation_scope_matches(conv["authorized_clinic_ids"], allowed_clinic_ids)
                )
            ):
                raise PermissionError("Forbidden")
            turns = await conn.fetch(
                """
                SELECT id, idx, role, text_tokenized, intent, standalone_question, tables, row_count, latency_ms, created_at
                FROM chatbot.turns
                WHERE conversation_id = $1
                ORDER BY idx ASC;
                """,
                conversation_id,
            )
        return {**{key: conv[key] for key in conv.keys() if key != "authorized_clinic_ids"}, "turns": [dict(t) for t in turns]}

    async def delete_conversation(self, conversation_id: uuid.UUID, user_id: str) -> bool:
        pool = await get_pool()
        async with pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM chatbot.conversations WHERE id = $1 AND user_id = $2;",
                conversation_id,
                str(user_id),
            )
            return res.endswith("1")

    async def log_token_usage(
        self,
        *,
        conversation_id: uuid.UUID | None,
        turn_id: uuid.UUID | None,
        user_id: str,
        call_name: str,
        model: str,
        prompt_version: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        cost_usd: float,
        cached: bool = False,
        routing_method: str = "",
    ) -> None:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO chatbot.token_usage (
                    id, conversation_id, turn_id, user_id, call_name, model, prompt_version,
                    prompt_tokens, completion_tokens, total_tokens, cost_usd, cached, routing_method
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13);
                """,
                uuid.uuid4(),
                conversation_id,
                turn_id,
                str(user_id),
                call_name,
                model,
                prompt_version,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                cost_usd,
                cached,
                routing_method,
            )

    async def save_feedback(self, *, turn_id: uuid.UUID, user_id: str, rating: int, comment_tokenized: str | None = None) -> uuid.UUID:
        fid = uuid.uuid4()
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO chatbot.feedback (id, turn_id, user_id, rating, comment_tokenized)
                VALUES ($1, $2, $3, $4, $5);
                """,
                fid,
                turn_id,
                str(user_id),
                rating,
                comment_tokenized,
            )
        return fid

    async def get_system_metrics(self) -> dict[str, Any]:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) FILTER (WHERE role = 'assistant') AS total_queries,
                    COUNT(*) FILTER (WHERE role = 'assistant' AND error IS NULL) AS successful_queries,
                    COUNT(*) FILTER (WHERE role = 'assistant' AND error IS NOT NULL) AS failed_queries,
                    COALESCE(AVG(latency_ms) FILTER (WHERE role = 'assistant'), 0) AS avg_latency_ms,
                    COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost_usd), 0) AS total_cost_usd
                FROM chatbot.turns;
                """
            )
        return {
            "total_queries": int(row["total_queries"] or 0),
            "successful_queries": int(row["successful_queries"] or 0),
            "failed_queries": int(row["failed_queries"] or 0),
            "avg_latency_ms": round(float(row["avg_latency_ms"] or 0.0), 2),
            "total_tokens_consumed": int(row["total_tokens"] or 0),
            "total_estimated_cost_usd": round(float(row["total_cost_usd"] or 0.0), 6),
        }

    async def get_turn_trace(self, turn_id: uuid.UUID) -> dict[str, Any] | None:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT id, conversation_id, role, intent, standalone_question, sql, tables,
                       rewrites, warnings, pipeline_trace, error, latency_ms, created_at
                FROM chatbot.turns
                WHERE id = $1;
                """,
                turn_id,
            )
        return dict(row) if row else None
