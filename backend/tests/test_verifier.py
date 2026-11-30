import pytest

from app.catalog.value_index import find_closest_value_for_column
from app.sql.verifier import _extract_like_filters, verify_and_maybe_retry


def test_extract_like_filters():
    filters = _extract_like_filters(
        "SELECT pm.id FROM patient_master pm JOIN comorbidity_master cm ON cm.id = 1 WHERE cm.name ILIKE '%diabtes%'"
    )
    assert ("comorbidity_master", "name", "diabtes") in filters


@pytest.mark.asyncio
async def test_verifier_strips_sensitive_columns_and_finds_trigram_match():
    res = await verify_and_maybe_retry(
        sql="SELECT id FROM patient_master",
        columns=["id", "id_number"],
        rows=[{"id": 1, "id_number": "SECRET"}],
        candidate_tables=["patient_master"],
    )
    assert res.columns == ["id"]
    assert res.rows == [{"id": 1}]

    # Verify trigram value lookup against populated catalog_values
    match = await find_closest_value_for_column("diabtes", "comorbidity_master", "name", min_sim=0.30)
    assert match is not None
    assert "diabet" in match.normalized_value
