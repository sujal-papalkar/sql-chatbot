import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api import admin
from app.core.auth import CurrentUser
from app.catalog.models import CatalogColumn, CatalogTable


@pytest.mark.asyncio
async def test_verify_feedback_reject_and_approve(monkeypatch):
    fb_id = uuid.uuid4()
    turn_id = uuid.uuid4()
    reviewer = CurrentUser(user_id="rev_1", role="super_admin", name="Reviewer")

    fake_conn = AsyncMock()
    fake_conn.transaction = MagicMock()
    fake_conn.fetchrow = AsyncMock(
        return_value={
            "id": fb_id,
            "turn_id": turn_id,
            "promoted_example_id": None,
            "standalone_question": "How many active patients are registered?",
            "generated_sql": "SELECT COUNT(DISTINCT id) AS total_count FROM public.patient_master WHERE is_active = TRUE",
        }
    )
    fake_conn.fetchval = AsyncMock(return_value=uuid.uuid4())
    fake_conn.execute = AsyncMock()

    fake_pool = MagicMock()
    fake_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=fake_conn)
    fake_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

    monkeypatch.setattr(admin, "get_pool", AsyncMock(return_value=fake_pool))

    # Reject path
    res_rej = await admin.verify_feedback(
        fb_id, admin.FeedbackVerifyRequest(action="reject"), reviewer=reviewer
    )
    assert res_rej["status"] == "rejected"

    # Approve path with independent verification
    fake_cache = SimpleNamespace(
        version="verified-test",
        tables={"patient_master": CatalogTable(table_name="patient_master", schema_name="public", columns=[CatalogColumn(table_name="patient_master", column_name="id", data_type="integer"), CatalogColumn(table_name="patient_master", column_name="is_active", data_type="boolean")])},
        one_to_many_tables=set(),
        security_tables=set(),
        patient_root="patient_master",
        base_to_views={},
        view_sources={},
        fks=[],
    )
    monkeypatch.setattr(admin, "_ensure_cache_loaded", AsyncMock(return_value=fake_cache))
    monkeypatch.setattr(admin, "validate_and_rewrite_sql", lambda sql, **kwargs: sql)
    monkeypatch.setattr(admin, "run_readonly_query", AsyncMock(return_value=(["total_count"], [{"total_count": 20}])))
    monkeypatch.setattr(admin.llm_client, "embed_text_cached", AsyncMock(return_value=[0.1, 0.2]))
    monkeypatch.setattr(admin, "invalidate_retrieval_cache", lambda: None)

    res_app = await admin.verify_feedback(
        fb_id, admin.FeedbackVerifyRequest(action="approve", reference_sql="SELECT COUNT(id) AS total_count FROM public.patient_master WHERE is_active"), reviewer=reviewer
    )
    assert res_app["status"] == "approved"
    assert res_app["example_id"]
    assert "verified_sql_regressions" in fake_conn.fetchval.await_args.args[0]
    monkeypatch.setattr(admin, "run_readonly_query", AsyncMock(side_effect=[
        (["total_count"], [{"total_count": 20}]), (["total_count"], [{"total_count": 19}]),
    ]))
    with pytest.raises(HTTPException) as mismatch:
        await admin.verify_feedback(
            fb_id, admin.FeedbackVerifyRequest(action="approve", reference_sql="SELECT COUNT(id) AS total_count FROM public.patient_master WHERE is_active"),
            reviewer=reviewer,
        )
    assert mismatch.value.status_code == 422


@pytest.mark.asyncio
async def test_verify_feedback_blocks_unsafe_sql(monkeypatch):
    fb_id = uuid.uuid4()
    reviewer = CurrentUser(user_id="rev_1", role="super_admin", name="Reviewer")

    fake_conn = AsyncMock()
    fake_conn.transaction = MagicMock()
    fake_conn.fetchrow = AsyncMock(
        return_value={
            "id": fb_id,
            "turn_id": uuid.uuid4(),
            "standalone_question": "Drop users",
            "generated_sql": "DROP TABLE patient_master",
        }
    )
    fake_pool = MagicMock()
    fake_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=fake_conn)
    fake_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

    monkeypatch.setattr(admin, "get_pool", AsyncMock(return_value=fake_pool))
    monkeypatch.setattr(admin, "_ensure_cache_loaded", AsyncMock(return_value=SimpleNamespace(
        tables={}, one_to_many_tables=set(), security_tables=set(),
        patient_root="", base_to_views={}, view_sources={}, fks=[],
    )))

    with pytest.raises(HTTPException) as exc:
        await admin.verify_feedback(
            fb_id, admin.FeedbackVerifyRequest(action="approve", reference_sql="SELECT COUNT(id) AS total_count FROM public.patient_master WHERE is_active"), reviewer=reviewer
        )
    assert exc.value.status_code == 422


def test_feedback_equivalence_keeps_null_empty_case_and_value_types_distinct():
    from app.learning.verification import result_multiset

    distinct = [None, "", "Code", "code", 4, "4"]
    assert len({tuple(result_multiset([{"value": value}])) for value in distinct}) == len(distinct)
    assert result_multiset([{"value": 4}, {"value": 4}]) != result_multiset([{"value": 4}])
