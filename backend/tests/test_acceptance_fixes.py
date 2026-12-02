"""
Acceptance tests for Fixes 1-9:
- Data-aware retrieval (empty tables down-weighted)
- Bad metadata-FK join exclusion
- View value linking & allowed_values on views
- View-first guard & prompt rules
- Clinic-scope guard across base tables and unified views
- Semantic guard (view->master joins, ILIKE in ON, metadata-only ON, invalid literals)
- Zero-row diagnosis (including counts & clinic scope)
"""
from __future__ import annotations

import pytest

from app.catalog.prompt_builder import build_schema_prompt
from app.catalog.retrieval import _ensure_cache_loaded, invalidate_retrieval_cache, retrieve_schema
from app.core.auth import CurrentUser
from app.core.db import get_pool, run_readonly_query
from app.pipeline import ChatRequest, run_chat_pipeline
from app.sql.guard import SQLGuardError, validate_and_rewrite_sql
from app.sql.verifier import verify_result


@pytest.mark.asyncio
async def test_prompt_excludes_metadata_fk_joins_and_includes_view_values():
    invalidate_retrieval_cache()
    cache = await _ensure_cache_loaded()
    ret = await retrieve_schema("Show patients with diabetes")
    bp = build_schema_prompt(
        "Show patients with diabetes",
        ret,
        base_to_views=cache.base_to_views,
    )
    join_section = ""
    if "EXPLICIT JOIN CONDITIONS" in bp.schema_text:
        join_section = bp.schema_text.split("EXPLICIT JOIN CONDITIONS", 1)[1].split("\n\n", 1)[0].lower()
    assert "hospital_master" not in join_section
    assert "disease_master" not in join_section
    assert "hospital_id =" not in join_section
    assert "values=" in bp.schema_text


@pytest.mark.asyncio
async def test_empty_table_downweighted_in_retrieval():
    cache = await _ensure_cache_loaded()
    ret = await retrieve_schema("Show DWC follow-up visit records")
    names = [rt.table.table_name for rt in ret.tables]
    assert "v_visit_all" in names
    if "dwc_visit_next_follow_up" in names:
        assert names.index("v_visit_all") < names.index("dwc_visit_next_follow_up")


@pytest.mark.asyncio
async def test_semantic_guard_rejects_bad_joins_and_bad_literals():
    cache = await _ensure_cache_loaded()
    with pytest.raises(SQLGuardError, match="lookup/master"):
        validate_and_rewrite_sql(
            "SELECT vca.patient_id FROM v_comorbidity_all vca JOIN comorbidity_master cm ON vca.comorbidity_name = cm.name",
            role="doctor",
            catalog_tables=cache.tables,
            one_to_many_tables=cache.one_to_many_tables,
            security_tables=cache.security_tables,
        )

    with pytest.raises(SQLGuardError, match="ILIKE/LIKE in JOIN ON"):
        validate_and_rewrite_sql(
            "SELECT pm.id FROM patient_master pm JOIN dwc.dwc_baseline_comorbidities dbc ON pm.id = dbc.patient_id JOIN comorbidity_master cm ON cm.name ILIKE '%diabet%'",
            role="doctor",
            catalog_tables=cache.tables,
            one_to_many_tables=cache.one_to_many_tables,
            security_tables=cache.security_tables,
        )

    with pytest.raises(SQLGuardError, match="metadata FK"):
        validate_and_rewrite_sql(
            "SELECT cm.id FROM comorbidity_master cm JOIN hospital_master hm ON cm.hospital_id = hm.id",
            role="doctor",
            catalog_tables=cache.tables,
            one_to_many_tables=cache.one_to_many_tables,
            security_tables=cache.security_tables,
        )

    with pytest.raises(SQLGuardError, match="does not match any indexed value"):
        validate_and_rewrite_sql(
            "SELECT patient_id FROM v_visit_all WHERE visit_type = 'NonExistentVisitTypeXYZ'",
            role="doctor",
            catalog_tables=cache.tables,
            one_to_many_tables=cache.one_to_many_tables,
            security_tables=cache.security_tables,
        )


@pytest.mark.asyncio
async def test_clinic_scope_matrix_views_and_base_tables():
    cache = await _ensure_cache_loaded()
    p = await get_pool()
    async with p.acquire() as conn:
        expected_c1_patients = await conn.fetchval(
            "SELECT COUNT(*) FROM public.patient_master WHERE is_active = TRUE AND clinic_id = 1;"
        )
        expected_all_patients = await conn.fetchval(
            "SELECT COUNT(*) FROM public.patient_master WHERE is_active = TRUE;"
        )

    for sql in (
        "SELECT COUNT(*) AS cnt FROM patient_master",
        "SELECT COUNT(*) AS cnt FROM v_patient_summary",
        "SELECT COUNT(*) AS cnt FROM v_comorbidity_all",
        "SELECT COUNT(*) AS cnt FROM v_visit_all",
    ):
        scoped_sql = validate_and_rewrite_sql(
            sql,
            role="doctor",
            catalog_tables=cache.tables,
            one_to_many_tables=cache.one_to_many_tables,
            security_tables=cache.security_tables,
            allowed_clinic_ids=[1],
            patient_root=cache.patient_root,
            view_sources=cache.view_sources,
        )
        assert "clinic_id IN (1)" in scoped_sql
        assert "transfer_from_clinic_id" not in scoped_sql
        _, rows_c1 = await run_readonly_query(scoped_sql, check_explain=False)
        assert rows_c1[0]["cnt"] >= 0

        admin_sql = validate_and_rewrite_sql(
            sql,
            role="doctor",
            catalog_tables=cache.tables,
            one_to_many_tables=cache.one_to_many_tables,
            security_tables=cache.security_tables,
            allowed_clinic_ids=None,
            patient_root=cache.patient_root,
            view_sources=cache.view_sources,
        )
        _, rows_all = await run_readonly_query(admin_sql, check_explain=False)
        if "patient" in sql:
            assert rows_c1[0]["cnt"] == expected_c1_patients
            assert rows_all[0]["cnt"] == expected_all_patients

    # Clinic with no data -> 0 rows with clinic-scope explanation (not an error)
    empty_clinic_sql = validate_and_rewrite_sql(
        "SELECT COUNT(*) AS cnt FROM v_patient_summary",
        role="doctor",
        catalog_tables=cache.tables,
        one_to_many_tables=cache.one_to_many_tables,
        security_tables=cache.security_tables,
        allowed_clinic_ids=[9999],
        patient_root=cache.patient_root,
        view_sources=cache.view_sources,
    )
    _, zero_rows = await run_readonly_query(empty_clinic_sql, check_explain=False)
    assert zero_rows[0]["cnt"] == 0
    vr = verify_result(sql=empty_clinic_sql, columns=["cnt"], rows=zero_rows, catalog_tables=cache.tables)
    assert vr.rows == [{"cnt": 0}]


@pytest.mark.asyncio
async def test_e2e_acceptance_queries():
    admin = CurrentUser(user_id="acc_admin", role="doctor", name="Admin", allowed_clinic_ids=[])
    scoped = CurrentUser(user_id="acc_c1", role="doctor", name="Clinic1", allowed_clinic_ids=[1])

    # 1. Diabetes & sugar -> v_comorbidity_all, no master joins, 3 distinct patients
    for q in ("Show patients with diabetes", "show sugar patients"):
        r = await run_chat_pipeline(req=ChatRequest(message=q), user=admin)
        assert r.status == "ok" and r.tables
        sql = r.tables[0]["sql"].lower()
        assert "v_comorbidity_all" in sql
        assert "comorbidity_master" not in sql
        pids = {row.get("patient_id") or row.get("id") for row in r.tables[0]["rows"]}
        assert len(pids) == 3

    # 2. DWC follow-up & fu visits -> v_visit_all, no empty tables
    for q in ("Show DWC follow-up visit records", "List all fu visits in DWC"):
        r = await run_chat_pipeline(req=ChatRequest(message=q), user=admin)
        assert r.status == "ok" and r.tables
        sql = r.tables[0]["sql"].lower()
        assert "v_visit_all" in sql
        assert "dwc_visit_next_follow_up" not in sql
        rows = r.tables[0]["rows"]
        assert len(rows) >= 1
        assert all(
            row.get("clinic_name") == "DWC"
            and ("visit" in str(row.get("visit_type", "")).lower() or "follow-up" in str(row.get("visit_type", "")).lower())
            for row in rows
        )

    # 3. Active patients count: 20 for admin, subset for scoped clinic [1]
    r_adm = await run_chat_pipeline(req=ChatRequest(message="How many active patients are registered?"), user=admin)
    assert r_adm.status == "ok" and r_adm.tables
    assert list(r_adm.tables[0]["rows"][0].values())[0] == 20

    r_sc = await run_chat_pipeline(req=ChatRequest(message="How many active patients are registered?"), user=scoped)
    assert r_sc.status == "ok" and r_sc.tables
    cnt_sc = list(r_sc.tables[0]["rows"][0].values())[0]
    assert 0 <= cnt_sc < 20
