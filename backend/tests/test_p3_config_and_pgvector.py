from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.config import settings
from app.core.db import check_pgvector_production
from app.llm.client import calculate_cost


def test_unknown_model_pricing_returns_none():
    assert calculate_cost("gpt-4o-mini", 1000, 500) is not None
    assert calculate_cost("unknown-custom-model-x", 1000, 500) is None


@pytest.mark.asyncio
async def test_pgvector_required_outside_dev():
    fake_conn = AsyncMock()
    fake_conn.fetchval = AsyncMock(return_value=False)
    fake_pool = MagicMock()
    fake_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=fake_conn)
    fake_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("app.core.db.get_pool", new=AsyncMock(return_value=fake_pool)),
        patch.object(settings, "app_env", "prod"),
    ):
        with pytest.raises(RuntimeError, match="pgvector"):
            await check_pgvector_production()

    # In dev, check_pgvector_production is a no-op
    with patch.object(settings, "app_env", "dev"):
        await check_pgvector_production()
