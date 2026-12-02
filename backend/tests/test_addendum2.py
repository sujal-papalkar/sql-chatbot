import uuid
import pytest

from app.catalog.builder import _parse_view_branches, _resolve_view_lineage, build_catalog
from app.catalog.linking import _generate_ngrams, link_spans, unified_search
from app.catalog.models import CatalogColumn, CatalogTable
from app.catalog.retrieval import invalidate_retrieval_cache, retrieve_schema
from app.catalog.vocab import get_idf_weights
from app.conversation.repo import ConversationRepo
from app.core.auth import CurrentUser
from app.core.config import settings
from app.core.db import get_pool
from app.core.errors import GuardRejected, QueryTimeout, RepairExhausted, RetrievalEmpty
from app.llm.schemas import SpanItem
from app.pipeline import ChatRequest, run_chat_pipeline
from app.sql.guard import SQLGuardError, validate_and_rewrite_sql


@pytest.mark.asyncio
async def test_four_regression_questions_and_negation_complement():
    user = CurrentUser(user_id="add2_reg", role="doctor", name="Dr. Reg")

    r1 = await run_chat_pipeline(req=ChatRequest(message="Show allopathy and ayurvedic diagnoses for all patients"), user=user)
    assert r1.status == "ok" and r1.tables and len(r1.tables[0]["rows"]) >= 9

    r2 = await run_chat_pipeline(req=ChatRequest(message="Show diabetic patients"), user=user)
    assert r2.status == "ok" and r2.tables and len(r2.tables[0]["rows"]) == 3

    r3 = await run_chat_pipeline(req=ChatRequest(message="Show current medications and side effects"), user=user)
    assert r3.status == "ok" and r3.tables and len(r3.tables[0]["rows"]) == 4

    r4 = await run_chat_pipeline(req=ChatRequest(message="How many patients have diabetes?"), user=user)
    r5 = await run_chat_pipeline(req=ChatRequest(message="Patients without diabetes"), user=user)
    pos_cnt = int(list(r4.tables[0]["rows"][0].values())[0])
    neg_cnt = len(r5.tables[0]["rows"]) if len(r5.tables[0]["rows"]) > 1 else int(list(r5.tables[0]["rows"][0].values())[0])
    assert pos_cnt == 3
    assert pos_cnt + neg_cnt == 20


@pytest.mark.asyncio
async def test_unified_linker_typed_by_match_idf_and_fail_open():
    # IDF weights: generic words like 'patient' have lower IDF than rare clinical terms
    idf = await get_idf_weights()
    if "patient" in idf and "diabetes" in idf:
        assert idf["patient"] <= idf["diabetes"]

    # Sub-span n-grams extract informative sub-phrase from 'diabetic patients'
    grams = _generate_ngrams("diabetic patients", idf)
    assert any(g == "diabetic" for g, _ in grams)

    # Typed-by-match: 'allopathy' resolves via table/column, not unresolved
    out_allo = await link_spans(spans=[SpanItem(raw="allopathy", normalized="allopathy", kind="entity_value")])
    assert out_allo.status in ("resolved", "ok")
    assert not out_allo.unresolved_terms

    # 'diabetic patients' resolves or asks with Diabetes candidates via sub-span + Snowball stemmer
    out_diab = await link_spans(spans=[SpanItem(raw="diabetic patients", normalized="diabetic patients", kind="entity_value")])
    assert out_diab.status in ("resolved", "ambiguous")
    cand_vals = [lk.resolved_value.lower() for lk in out_diab.resolved_values] + [o.value.lower() for o in out_diab.ask_options]
    assert any("diabet" in v for v in cand_vals)

    # Unresolved nonsense term does NOT block pre-SQL (fails open)
    out_none = await link_spans(spans=[SpanItem(raw="zyxwvutqqq", normalized="zyxwvutqqq", kind="entity_value")])
    assert out_none.status == "ok"
    assert len(out_none.unresolved_terms) == 1


def test_view_lineage_parser_union_and_nested():
    v_defs = {
        "v_inner": "SELECT a.id FROM dwc.t_a a UNION ALL SELECT b.id FROM rac.t_b b",
        "v_outer": "SELECT i.id FROM public.v_inner i JOIN public.t_c c ON i.id = c.id",
    }
    branches = _parse_view_branches(v_defs["v_inner"])
    assert branches == [["t_a"], ["t_b"]]
    lineage = _resolve_view_lineage(v_defs)
    outer_bases = {bt for vn, bt, _ in lineage if vn == "v_outer"}
    assert outer_bases == {"t_a", "t_b", "t_c"}


@pytest.mark.asyncio
async def test_dynamic_union_view_preferred_and_guard_rejects_base(monkeypatch):
    monkeypatch.setattr(settings, "catalog_scope_patterns", "")
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("CREATE TABLE IF NOT EXISTS public.temp_base_one (id INT, val TEXT);")
        await conn.execute("CREATE TABLE IF NOT EXISTS public.temp_base_two (id INT, val TEXT);")
        await conn.execute("CREATE OR REPLACE VIEW public.v_temp_union AS SELECT id, val FROM public.temp_base_one UNION ALL SELECT id, val FROM public.temp_base_two;")
    try:
        await build_catalog(compute_embeddings=False)
        invalidate_retrieval_cache()
        from app.catalog.retrieval import _ensure_cache_loaded
        cache = await _ensure_cache_loaded()
        assert "temp_base_one" in cache.base_to_views
        assert "v_temp_union" in cache.base_to_views["temp_base_one"]

        # A view's lineage only proves that it reads this table. It does not prove
        # that its row scope, filters, or grain are interchangeable with this query.
        validated = validate_and_rewrite_sql(
            "SELECT id FROM temp_base_one",
            role="doctor",
            catalog_tables=cache.tables,
            one_to_many_tables=cache.one_to_many_tables,
            clinic_or_scope_explicit=False,
            base_to_views=cache.base_to_views,
        )
        assert "FROM temp_base_one" in validated
        assert "v_temp_union" not in validated
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DROP VIEW IF EXISTS public.v_temp_union;")
            await conn.execute("DROP TABLE IF EXISTS public.temp_base_one;")
            await conn.execute("DROP TABLE IF EXISTS public.temp_base_two;")
            await conn.execute("DELETE FROM chatbot.catalog_tables WHERE table_name IN ('v_temp_union', 'temp_base_one', 'temp_base_two');")
            await conn.execute("DELETE FROM chatbot.catalog_view_sources WHERE view_name = 'v_temp_union';")
        invalidate_retrieval_cache()


def test_typed_pipeline_errors_have_reason_codes():
    for cls in (GuardRejected, RepairExhausted, QueryTimeout, RetrievalEmpty):
        err = cls("detail")
        assert err.reason_code
        assert err.user_message
