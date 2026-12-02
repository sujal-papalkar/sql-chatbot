import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.conversation.repo import ConversationRepo
from app.core.auth import CurrentUser
from app.llm.client import LLMCallMeta
from app.llm.schemas import CarriedFilters, IntentResult, SQLGenerationResult, SQLQueryItem, SpanItem
from app.pipeline import ChatRequest, run_chat_pipeline


def _meta(call_name: str) -> LLMCallMeta:
    return LLMCallMeta(
        call_name=call_name,
        model="gpt-4o-mini",
        prompt_version="test",
        prompt_tokens=10,
        completion_tokens=10,
        total_tokens=20,
        cost_usd=0.0,
        latency_ms=1,
    )


@pytest.mark.asyncio
async def test_regression_diagnosis_of_patil_disambiguation():
    user = CurrentUser(user_id="reg_patil", role="doctor", name="Dr. Reg")
    cid = uuid.uuid4()
    try:
        r1 = await run_chat_pipeline(req=ChatRequest(conversation_id=cid, message="Diagnosis of Patil"), user=user)
        assert r1.status == "ok"
        assert "Multiple active patients match" in r1.answer
        assert "RCC-" in r1.answer
        assert "Suresh Ramrao Patil" in r1.answer
        assert "Shweta Manoj Patil" in r1.answer

        r2 = await run_chat_pipeline(req=ChatRequest(conversation_id=cid, message="the second one"), user=user)
        assert r2.status == "ok"
        assert "Multiple active patients match" not in r2.answer
    finally:
        await ConversationRepo().delete_conversation(cid, user.user_id)


def _sql_only_mock(sql_results):
    it = iter(sql_results if isinstance(sql_results, list) else [sql_results])
    last = None
    async def _side_effect(*, task, user_prompt="", **kwargs):
        nonlocal last
        if task == "intent":
            msg = user_prompt.split("Latest User Message:")[-1].strip()
            return IntentResult(intent="data_query", standalone_question=msg, normalized_question=msg), _meta("intent")
        try:
            last = next(it)
        except StopIteration:
            pass
        return last, _meta("sql")
    return _side_effect


@pytest.mark.asyncio
async def test_regression_allopathy_and_ayurvedic_diagnoses():
    user = CurrentUser(user_id="reg_allo_ayur", role="doctor", name="Dr. Reg")
    sql = (
        "SELECT p.id, CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name, "
        "d.clinic_name, d.stage, d.system, d.disease_type_name, d.ayurvedic_nidan_name "
        "FROM public.v_diagnosis_all d "
        "INNER JOIN public.patient_master p ON d.patient_id = p.id"
    )
    gen = SQLGenerationResult(status="ok", queries=[SQLQueryItem(title="Allopathy and Ayurvedic Diagnoses", sql=sql, counts="records")])
    with patch("app.sql.generator.llm_client.parse_structured", new=AsyncMock(side_effect=_sql_only_mock(gen))):
        r = await run_chat_pipeline(
            req=ChatRequest(message="Show allopathy and ayurvedic diagnoses for all patients"),
            user=user,
        )
    assert r.status == "ok"
    assert r.tables and len(r.tables[0]["rows"]) >= 9


@pytest.mark.asyncio
async def test_regression_baseline_chemo_and_radiation_history():
    user = CurrentUser(user_id="reg_chemo", role="doctor", name="Dr. Reg")
    sql = (
        "SELECT p.id, CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name, "
        "c.clinic_name, c.stage, c.chemo_radiation_type, c.cycle_no "
        "FROM public.v_chemo_radiation_all c "
        "INNER JOIN public.patient_master p ON c.patient_id = p.id "
        "WHERE c.stage = 'baseline'"
    )
    gen = SQLGenerationResult(status="ok", queries=[SQLQueryItem(title="Baseline Chemotherapy and Radiation", sql=sql, counts="records")])
    with patch("app.sql.generator.llm_client.parse_structured", new=AsyncMock(side_effect=_sql_only_mock(gen))):
        r = await run_chat_pipeline(
            req=ChatRequest(message="Show baseline chemotherapy and radiation history"),
            user=user,
        )
    assert r.status == "ok"


@pytest.mark.asyncio
async def test_regression_diet_habit_records_no_clarification():
    user = CurrentUser(user_id="reg_diet", role="doctor", name="Dr. Reg")
    clarify = SQLGenerationResult(status="needs_clarification", clarification_question="Which columns?")
    best_sql = SQLGenerationResult(
        status="ok",
        queries=[
            SQLQueryItem(
                title="Patient Diet Habit Records",
                sql="SELECT p.id, CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name, d.id AS habit_id FROM dwc.dwc_diet_habit d INNER JOIN public.patient_master p ON d.patient_id = p.id",
                counts="records",
            )
        ],
    )
    with patch("app.sql.generator.llm_client.parse_structured", new=AsyncMock(side_effect=_sql_only_mock([clarify, best_sql]))):
        r = await run_chat_pipeline(req=ChatRequest(message="Show patient diet habit records"), user=user)
    assert r.status == "ok"
    assert "what specific details" not in r.answer.lower()
    assert r.tables


@pytest.mark.asyncio
async def test_regression_diabetic_nephropathy():
    user = CurrentUser(user_id="reg_neph", role="doctor", name="Dr. Reg")
    sql = (
        "SELECT p.id, CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name, d.disease_type_name "
        "FROM public.v_diagnosis_all d "
        "INNER JOIN public.patient_master p ON d.patient_id = p.id "
        "WHERE d.disease_type_name ILIKE '%Diabetic Nephropathy%'"
    )
    gen = SQLGenerationResult(status="ok", queries=[SQLQueryItem(title="Diabetic Nephropathy", sql=sql, counts="records")])
    with patch("app.sql.generator.llm_client.parse_structured", new=AsyncMock(side_effect=_sql_only_mock(gen))):
        r = await run_chat_pipeline(req=ChatRequest(message="Diabetic Nephropathy"), user=user)
    assert r.status == "ok"


@pytest.mark.asyncio
async def test_regression_iabetic_retinopathy_typo():
    user = CurrentUser(user_id="reg_ret", role="doctor", name="Dr. Reg")
    intent = IntentResult(
        intent="data_query",
        standalone_question="Show Diabetic Retinopathy records",
        normalized_question="Show Diabetic Retinopathy records",
        spans=[SpanItem(raw="iabetic Retinopathy", normalized="Diabetic Retinopathy", kind="entity_value")],
        carried_filters=CarriedFilters(),
    )
    sql = (
        "SELECT p.id, CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name, c.complication_name "
        "FROM public.v_comorbidity_all c "
        "INNER JOIN public.patient_master p ON c.patient_id = p.id "
        "WHERE c.complication_name ILIKE '%Diabetic Retinopathy%'"
    )
    gen = SQLGenerationResult(status="ok", queries=[SQLQueryItem(title="Diabetic Retinopathy", sql=sql, counts="records")])

    async def _dispatch(task, **kwargs):
        if task == "intent":
            return intent, _meta("intent")
        return gen, _meta("sql")

    with patch("app.llm.client.llm_client.parse_structured", side_effect=_dispatch):
        r = await run_chat_pipeline(req=ChatRequest(message="iabetic Retinopathy"), user=user)
    assert r.status == "ok"


@pytest.mark.asyncio
async def test_regression_same_for_rac_followup():
    user = CurrentUser(user_id="reg_rac", role="doctor", name="Dr. Reg")
    cid = uuid.uuid4()
    try:
        r1 = await run_chat_pipeline(req=ChatRequest(conversation_id=cid, message="Show diabetic patients"), user=user)
        assert r1.status == "ok"
        r2 = await run_chat_pipeline(req=ChatRequest(conversation_id=cid, message="same for RAC"), user=user)
        assert r2.status == "ok"
        assert "rac" in (r2.standalone_question or "").lower()
    finally:
        await ConversationRepo().delete_conversation(cid, user.user_id)


@pytest.mark.asyncio
async def test_regression_show_diabetic_patients_3_rows():
    user = CurrentUser(user_id="reg_diab3", role="doctor", name="Dr. Reg")
    r = await run_chat_pipeline(req=ChatRequest(message="Show diabetic patients"), user=user)
    assert r.status == "ok"
    assert r.tables and len(r.tables[0]["rows"]) == 3


@pytest.mark.asyncio
async def test_regression_pateints_with_diabtes_after_filters():
    user = CurrentUser(user_id="reg_typo_reset", role="doctor", name="Dr. Reg")
    cid = uuid.uuid4()
    try:
        await run_chat_pipeline(req=ChatRequest(conversation_id=cid, message="Show diabetic patients"), user=user)
        await run_chat_pipeline(req=ChatRequest(conversation_id=cid, message="only females"), user=user)
        await run_chat_pipeline(req=ChatRequest(conversation_id=cid, message="in Pune"), user=user)
        r4 = await run_chat_pipeline(req=ChatRequest(conversation_id=cid, message="pateints with diabtes"), user=user)
        assert r4.status == "ok"
        assert "female" not in (r4.standalone_question or "").lower()
        assert "pune" not in (r4.standalone_question or "").lower()
        assert r4.tables and len(r4.tables[0]["rows"]) == 3
    finally:
        await ConversationRepo().delete_conversation(cid, user.user_id)
