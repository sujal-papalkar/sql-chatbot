import uuid
import pytest

from app.catalog.linking import link_spans
from app.catalog.models import CatalogColumn, CatalogTable
from app.catalog.retrieval import _ensure_cache_loaded
from app.conversation.models import ConversationState
from app.conversation.noise import analyze_noise
from app.core.auth import CurrentUser
from app.core.db import get_readonly_pool
from app.llm.schemas import SpanItem
from app.pii.guard import PIITokenizer
from app.pipeline import ChatRequest, run_chat_pipeline
from app.sql.guard import SQLGuardError, validate_and_rewrite_sql


@pytest.mark.asyncio
async def test_noise_detector_and_entity_linking():
    # Clean vs noisy detection
    clean = await analyze_noise("How many active patients are registered?")
    assert not clean.is_noisy

    noisy = await analyze_noise("pateints with diabtes on metformn")
    assert noisy.is_noisy
    assert noisy.noise_score > 0.20

    # Linking "diabtes" -> Type 2 Diabetes Mellitus, "metformn" -> Metformin
    out = await link_spans(
        spans=[
            SpanItem(raw="diabtes", normalized="diabetes", kind="entity_value", value_type_hint="comorbidity"),
            SpanItem(raw="metformn", normalized="metformin", kind="entity_value", value_type_hint="medicine"),
        ]
    )
    assert out.status in ("ok", "resolved")
    vals = {lk.resolved_value.lower() for lk in out.linked}
    assert any("diabetes" in v for v in vals)
    assert any("metformin" in v for v in vals)


@pytest.mark.asyncio
async def test_nonsense_term_runs_no_sql():
    user = CurrentUser(user_id="addendum_u1", role="doctor", name="Dr. A")
    resp = await run_chat_pipeline(
        req=ChatRequest(message="patients with zyxwvutqqq condition"),
        user=user,
    )
    assert not resp.tables
    ans_l = resp.answer.lower()
    assert any(k in ans_l for k in ("could not find", "clarify", "specific", "refer to"))


@pytest.mark.asyncio
async def test_pii_placeholder_survives_noisy_normalization():
    tok = PIITokenizer(known_names={"anil", "joshi"})
    masked = tok.tokenize_text("pateints named Anil Joshi with diabtes")
    assert "<PERSON_1>" in masked
    noise = await analyze_noise(masked)
    assert noise.is_noisy


def test_guard_left_join_to_inner_and_union_cte_is_active():
    cats = {
        "patient_master": CatalogTable(
            table_name="patient_master", schema_name="public", kind="patient_root", is_active_col=True,
            columns=[
                CatalogColumn(table_name="patient_master", column_name="id", data_type="INTEGER", is_pk=True),
                CatalogColumn(table_name="patient_master", column_name="first_name", data_type="TEXT"),
                CatalogColumn(table_name="patient_master", column_name="is_active", data_type="BOOLEAN"),
            ],
        ),
        "v_diagnosis_all": CatalogTable(
            table_name="v_diagnosis_all", schema_name="public", kind="view", is_active_col=False,
            columns=[
                CatalogColumn(table_name="v_diagnosis_all", column_name="patient_id", data_type="INTEGER"),
                CatalogColumn(table_name="v_diagnosis_all", column_name="system", data_type="TEXT"),
            ],
        ),
    }
    rw: list[str] = []
    # LEFT JOIN without IS NULL -> rewritten to INNER JOIN; is_active injected
    sql = "SELECT pm.first_name, vd.system FROM patient_master pm LEFT JOIN v_diagnosis_all vd ON pm.id = vd.patient_id"
    out = validate_and_rewrite_sql(sql, role="doctor", catalog_tables=cats, one_to_many_tables=set(), rewrites_out=rw)
    assert "LEFT" not in out.upper()
    assert "pm.is_active = TRUE" in out
    assert any("INNER JOIN" in r for r in rw)

    # UNION & CTE is_active enforcement
    union_sql = "WITH c AS (SELECT id FROM patient_master) SELECT id FROM c UNION SELECT id FROM patient_master"
    u_out = validate_and_rewrite_sql(union_sql, role="doctor", catalog_tables=cats, one_to_many_tables=set())
    assert u_out.lower().count("is_active = true") >= 2


@pytest.mark.asyncio
async def test_part_b_regression_diagnoses_and_medication_count():
    user = CurrentUser(user_id="addendum_part_b", role="doctor", name="Dr. B")

    # B1: Show allopathy and ayurvedic diagnoses for all patients -> no all-empty rows, system/disease_type_name present
    r_diag = await run_chat_pipeline(
        req=ChatRequest(message="Show allopathy and ayurvedic diagnoses for all patients"),
        user=user,
    )
    assert r_diag.tables
    rows_d = r_diag.tables[0]["rows"]
    assert len(rows_d) > 0 and len(rows_d) < 20  # Must NOT pad all 20 patients with empty LEFT JOIN rows
    cols_l = [c.lower() for c in r_diag.tables[0]["columns"]]
    assert any("system" in c or "disease" in c or "nidan" in c for c in cols_l)

    # B2: How many medication records are there? -> equals SELECT COUNT(*) FROM v_medication_all (4)
    ro = await get_readonly_pool()
    async with ro.acquire() as c:
        expected_med = await c.fetchval("SELECT COUNT(*) FROM public.v_medication_all;")
    r_med = await run_chat_pipeline(
        req=ChatRequest(message="How many medication records are there?"),
        user=user,
    )
    assert r_med.tables
    got_val = list(r_med.tables[0]["rows"][0].values())[0]
    assert int(got_val) == int(expected_med)
