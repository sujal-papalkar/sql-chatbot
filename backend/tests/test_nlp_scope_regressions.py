"""Regression tests for NLP normalization, baseline/visit scope, and SQL guard/verifier fixes."""
import uuid
import pytest

from app.catalog.models import CatalogColumn, CatalogTable
from app.catalog.retrieval import detect_record_scope, retrieve_schema
from app.conversation.intent import classify_intent
from app.conversation.models import ConversationState
from app.sql.guard import validate_and_rewrite_sql


def test_detect_record_scope():
    assert detect_record_scope("Show baseline allopathy diagnosis") == "baseline"
    assert detect_record_scope("Show visit allopathy diagnosis") == "visit"
    assert detect_record_scope("Show RAC follow-up records") == "visit"
    assert detect_record_scope("How many active patients are registered?") is None


@pytest.mark.asyncio
async def test_scope_retrieval_baseline_vs_visit():
    r_base = await retrieve_schema("Show baseline surgical history")
    base_names = [rt.table.table_name for rt in r_base.tables[:5]]
    assert any("baseline_surgical" in n for n in base_names)

    r_visit = await retrieve_schema("Show DWC visit symptoms")
    visit_names = [rt.table.table_name for rt in r_visit.tables[:5]]
    assert any("visit_symptom" in n or "visit" in n for n in visit_names)


def test_guard_injects_stage_on_unified_view_and_distinct_on_groupby():
    cats = {
        "patient_master": CatalogTable(
            table_name="patient_master",
            schema_name="public",
            kind="patient_root",
            is_active_col=True,
            columns=[
                CatalogColumn(table_name="patient_master", column_name="id", data_type="INTEGER", is_pk=True),
                CatalogColumn(table_name="patient_master", column_name="is_active", data_type="BOOLEAN"),
            ],
        ),
        "v_diagnosis_all": CatalogTable(
            table_name="v_diagnosis_all",
            schema_name="public",
            kind="view",
            is_active_col=False,
            columns=[
                CatalogColumn(table_name="v_diagnosis_all", column_name="patient_id", data_type="INTEGER"),
                CatalogColumn(table_name="v_diagnosis_all", column_name="stage", data_type="TEXT"),
                CatalogColumn(table_name="v_diagnosis_all", column_name="system", data_type="TEXT"),
            ],
        ),
    }
    rw: list[str] = []
    sql = "SELECT vd.system, COUNT(*) AS cnt FROM patient_master pm JOIN v_diagnosis_all vd ON pm.id = vd.patient_id GROUP BY vd.system"
    out = validate_and_rewrite_sql(
        sql,
        role="doctor",
        catalog_tables=cats,
        one_to_many_tables={"v_diagnosis_all"},
        counts_mode="patients",
        record_scope="visit",
        rewrites_out=rw,
    )
    assert "vd.stage = 'visit'" in out
    assert "COUNT(DISTINCT pm.id)" in out


@pytest.mark.asyncio
async def test_first_turn_informal_query_is_normalized():
    state = ConversationState(id=uuid.uuid4(), user_id="u1", role="doctor")
    intent_res, _, meta, _ = await classify_intent(safe_message="show sugar patients", state=state)
    assert meta is not None
    assert intent_res.intent == "data_query"
    assert "diabet" in intent_res.normalized_question.lower()
