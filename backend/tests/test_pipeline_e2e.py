import uuid
from datetime import datetime, timedelta, timezone
import asyncpg
import pytest

from app.catalog.builder import build_catalog
from app.catalog.retrieval import invalidate_retrieval_cache, retrieve_schema
from app.conversation.models import PendingAction, PendingOption, Turn
from app.conversation.repo import ConversationRepo
from app.core.auth import CurrentUser
from app.core.config import settings
from app.core.db import get_pool, get_readonly_pool
from app.pipeline import ChatRequest, run_chat_pipeline


@pytest.mark.asyncio
async def test_multiturn_standalone_rewrite_pipeline():
    user = CurrentUser(user_id="e2e_doc_1", role="doctor", name="Dr. Test")
    repo = ConversationRepo()
    conv_id = uuid.uuid4()
    try:
        r1 = await run_chat_pipeline(
            req=ChatRequest(conversation_id=conv_id, message="show diabetic patients"),
            user=user,
        )
        assert r1.conversation_id == conv_id
        assert r1.tables

        r2 = await run_chat_pipeline(
            req=ChatRequest(conversation_id=conv_id, message="only females"),
            user=user,
        )
        assert r2.standalone_question is not None
        assert "female" in r2.standalone_question.lower()
        assert "diabet" in r2.standalone_question.lower()

        r3 = await run_chat_pipeline(
            req=ChatRequest(conversation_id=conv_id, message="in Pune"),
            user=user,
        )
        assert "pune" in (r3.standalone_question or "").lower()

        r4 = await run_chat_pipeline(
            req=ChatRequest(conversation_id=conv_id, message="same for RAC"),
            user=user,
        )
        assert "rac" in (r4.standalone_question or "").lower()
    finally:
        await repo.delete_conversation(conv_id, user.user_id)


@pytest.mark.asyncio
async def test_yes_export_isolation_across_conversations():
    user = CurrentUser(user_id="e2e_doc_2", role="doctor", name="Dr. Export")
    repo = ConversationRepo()
    c1, c2 = uuid.uuid4(), uuid.uuid4()
    try:
        # "yes" without pending offer is NOT an export
        r_no_offer = await run_chat_pipeline(req=ChatRequest(conversation_id=c1, message="yes"), user=user)
        assert r_no_offer.file_job_id is None

        # Seed c1 and c2 with different results and offer_export on c1 only
        t1 = uuid.uuid4()
        t2 = uuid.uuid4()
        await repo.save_turn(Turn(id=t1, conversation_id=c1, idx=1, role="assistant", text_tokenized="Res 1", row_count=1))
        await repo.save_turn_results(t1, [{"title": "Conv1", "columns": ["x"], "rows": [{"x": 1}]}])
        await repo.update_conversation_state(
            conversation_id=c1,
            last_result_turn_id=t1,
            update_last_result=True,
            pending_action=PendingAction(
                type="offer_export",
                options=[PendingOption(label="Excel", value="excel")],
                question_ref="q1",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            ),
        )

        await repo.get_or_create_conversation(conversation_id=c2, user_id=user.user_id, role=user.role)
        await repo.save_turn(Turn(id=t2, conversation_id=c2, idx=0, role="assistant", text_tokenized="Res 2", row_count=1))
        await repo.save_turn_results(t2, [{"title": "Conv2", "columns": ["y"], "rows": [{"y": 2}]}])
        await repo.update_conversation_state(conversation_id=c2, last_result_turn_id=t2, update_last_result=True)

        # "yes" on c1 triggers export for c1
        r_exp = await run_chat_pipeline(req=ChatRequest(conversation_id=c1, message="yes"), user=user)
        assert r_exp.file_job_id is not None

        # c2's last_result_turn_id is still t2 and unaffected
        s2 = await repo.get_or_create_conversation(conversation_id=c2, user_id=user.user_id, role=user.role)
        assert s2.last_result_turn_id == t2
    finally:
        await repo.delete_conversation(c1, user.user_id)
        await repo.delete_conversation(c2, user.user_id)


@pytest.mark.asyncio
async def test_patient_disambiguation_second_one_without_llm():
    user = CurrentUser(user_id="e2e_doc_3", role="doctor", name="Dr. Pat")
    repo = ConversationRepo()
    conv_id = uuid.uuid4()
    try:
        r1 = await run_chat_pipeline(
            req=ChatRequest(conversation_id=conv_id, message="Diagnosis of Patil"),
            user=user,
        )
        assert "Multiple active patients match" in r1.answer

        r2 = await run_chat_pipeline(
            req=ChatRequest(conversation_id=conv_id, message="the second one"),
            user=user,
        )
        assert r2.tables or r2.answer
        assert "Multiple active patients match" not in r2.answer
    finally:
        await repo.delete_conversation(conv_id, user.user_id)


@pytest.mark.asyncio
async def test_dynamic_new_table_retrievable_without_code_change(monkeypatch):
    monkeypatch.setattr(settings, "catalog_scope_patterns", "")
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS public.temp_telehealth_sessions (
                id SERIAL PRIMARY KEY,
                patient_id INT REFERENCES public.patient_master(id),
                session_topic TEXT,
                is_active BOOLEAN DEFAULT TRUE
            );
            """
        )
    try:
        await build_catalog(compute_embeddings=False)
        invalidate_retrieval_cache()
        ret = await retrieve_schema("Show telehealth sessions for patients")
        names = [rt.table.table_name for rt in ret.tables]
        assert "temp_telehealth_sessions" in names
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DROP TABLE IF EXISTS public.temp_telehealth_sessions;")
            await conn.execute("DELETE FROM chatbot.catalog_tables WHERE table_name = 'temp_telehealth_sessions';")
        invalidate_retrieval_cache()


@pytest.mark.asyncio
async def test_readonly_role_cannot_read_chatbot_schema_or_be_superuser():
    ro_pool = await get_readonly_pool()
    async with ro_pool.acquire() as conn:
        is_super = await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user;")
        assert is_super is False
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetch("SELECT * FROM chatbot.conversations LIMIT 1;")
