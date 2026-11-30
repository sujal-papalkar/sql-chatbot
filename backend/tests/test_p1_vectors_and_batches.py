from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.catalog.linking import unified_search
from app.core.config import settings
from app.main import app


@pytest.mark.asyncio
async def test_unified_search_semantic_hit_when_lexical_misses():
    """P1-a: Lexical score is 0, only pgvector score matches 'diabetic' -> 'Diabetes'."""
    fake_conn = AsyncMock()
    # First fetch: lexical UNION ALL returns empty
    # Second fetch: pgvector UNION ALL returns 'Diabetes' with vec_sim = 0.92
    fake_conn.fetch = AsyncMock(
        side_effect=[
            [],
            [
                {
                    "source_type": "value",
                    "entity_type": "comorbidity",
                    "val": "Diabetes",
                    "norm_val": "diabetes",
                    "target_table": "comorbidity_master",
                    "target_column": "name",
                    "vec_sim": 0.92,
                }
            ],
        ]
    )
    fake_pool = MagicMock()
    fake_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=fake_conn)
    fake_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

    fake_cache = SimpleNamespace(tables={}, fks=[], one_to_many=set(), security_tables=set(), patient_root="patient_master", base_to_views={}, view_sources={})
    vec_status = {"disabled": False}

    with (
        patch("app.catalog.linking.get_pool", new=AsyncMock(return_value=fake_pool)),
        patch("app.catalog.linking.llm_client.embed_text_cached", new=AsyncMock(return_value=[0.1, 0.2, 0.3])),
        patch("app.catalog.retrieval._ensure_cache_loaded", new=AsyncMock(return_value=fake_cache)),
        patch("app.catalog.retrieval.get_scoped_tables", return_value=None),
        patch.object(settings, "openai_api_key", "sk-test"),
    ):
        cands = await unified_search("diabetic", limit=5, vector_status=vec_status)

    assert not vec_status["disabled"]
    assert len(cands) == 1
    assert cands[0].value == "Diabetes"
    assert cands[0].score_breakdown["vec"] == 0.92
    assert cands[0].score > 0.0


@pytest.mark.asyncio
async def test_unified_search_degrades_explicitly_when_embeddings_unavailable():
    """P1-a: Missing API key sets vector_disabled = True instead of silently using 0.0."""
    fake_conn = AsyncMock()
    fake_conn.fetch = AsyncMock(
        return_value=[
            {
                "source_type": "value",
                "entity_type": "comorbidity",
                "val": "Diabetes",
                "norm_val": "diabetes",
                "target_table": "comorbidity_master",
                "target_column": "name",
                "trgm_sim": 0.85,
            }
        ]
    )
    fake_pool = MagicMock()
    fake_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=fake_conn)
    fake_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    fake_cache = SimpleNamespace(tables={}, fks=[], one_to_many=set(), security_tables=set(), patient_root="patient_master", base_to_views={}, view_sources={})
    vec_status = {"disabled": False}

    with (
        patch("app.catalog.linking.get_pool", new=AsyncMock(return_value=fake_pool)),
        patch("app.catalog.retrieval._ensure_cache_loaded", new=AsyncMock(return_value=fake_cache)),
        patch("app.catalog.retrieval.get_scoped_tables", return_value=None),
        patch.object(settings, "openai_api_key", ""),
    ):
        cands = await unified_search("diabetes", limit=5, vector_status=vec_status)

    assert vec_status["disabled"] is True
    assert len(cands) == 1


def test_health_reports_embedding_coverage_and_readiness():
    """P1-b: /health reports coverage and ready=False when below embed_min_coverage."""
    client = TestClient(app, raise_server_exceptions=False)
    fake_conn = AsyncMock()
    # SELECT 1, COUNT(*) total_tables, COUNT(*) emb_count
    fake_conn.fetchval = AsyncMock(side_effect=[1, 100, 50])
    fake_pool = MagicMock()
    fake_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=fake_conn)
    fake_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("app.api.admin.get_pool", new=AsyncMock(return_value=fake_pool)),
        patch("app.api.admin.get_catalog_version", new=AsyncMock(return_value="v1")),
        patch("app.api.admin.llm_client.ping", new=AsyncMock(return_value=True)),
        patch.object(settings, "embed_min_coverage", 0.80),
    ):
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["tables_loaded"] == 100
        assert body["embedding_coverage"] == 0.5
        assert body["ready"] is False
        assert body["status"] == "not_ready"
