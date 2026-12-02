from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.answer.composer import generate_suggestions_from_catalog
from app.catalog.builder import _classify_column_role, _classify_domains_for_tables
from app.catalog.models import CatalogColumn, CatalogFK, CatalogTable
from app.catalog.prompt_builder import _col_relevance
from app.catalog.retrieval import _CatalogCache, detect_explicit_scope
from app.conversation.patient_resolver import resolve_patients_before_sql
from app.pii.guard import PIITokenizer


def test_metadata_driven_column_roles_domains_and_prompt_priority():
    # Renamed domain tables: no allopathy/chemo/patient_master/rcc_no/first_name
    grouped = {
        ("public", "subject_registry"): {"cols": [{"name": "id"}, {"name": "subject_code"}, {"name": "given_name"}]},
        ("public", "onco_regimen"): {"cols": [{"name": "id"}, {"name": "subject_id"}]},
        ("public", "onco_response"): {"cols": [{"name": "id"}, {"name": "subject_id"}]},
    }
    fks = [
        {"src_table": "onco_regimen", "src_column": "subject_id", "dst_table": "subject_registry"},
        {"src_table": "onco_response", "src_column": "subject_id", "dst_table": "subject_registry"},
    ]
    domains = _classify_domains_for_tables(grouped, fks, {})
    assert domains["onco_regimen"] == "onco"
    assert domains["onco_response"] == "onco"

    assert _classify_column_role("subject_code", "TEXT", False, False, distinct_count=50, total_rows=50) == "identifier"
    assert _classify_column_role("given_name", "TEXT", False, False) == "name_part"
    assert _classify_column_role("site_ref_id", "INTEGER", False, True, fk_target_table="clinic_sites", clinic_tables={"clinic_sites"}) == "clinic_ref"
    assert _classify_column_role("created_at", "TIMESTAMPTZ", False, False) == "audit"

    c_id = CatalogColumn(table_name="t", column_name="code", data_type="TEXT", role="identifier")
    c_lbl = CatalogColumn(table_name="t", column_name="title", data_type="TEXT", role="label")
    c_aud = CatalogColumn(table_name="t", column_name="created_at", data_type="TIMESTAMPTZ", role="audit")
    c_pii = CatalogColumn(table_name="t", column_name="given_name", data_type="TEXT", role="name_part")
    assert _col_relevance(c_id, set()) > _col_relevance(c_lbl, set()) > _col_relevance(c_aud, set()) > _col_relevance(c_pii, set())


def test_catalog_driven_suggestions_and_scope_detection():
    tables = {
        "subject_registry": CatalogTable(table_name="subject_registry", schema_name="public", domain="subjects", kind="patient_root"),
        "onco_regimen": CatalogTable(table_name="onco_regimen", schema_name="public", domain="oncology", kind="table"),
    }
    fks = [CatalogFK(src_table="onco_regimen", src_column="subject_id", dst_table="subject_registry", dst_column="id")]
    sugg = generate_suggestions_from_catalog(
        used_tables=["subject_registry"],
        catalog_tables=tables,
        fks=fks,
        total_rows=10,
        has_single_count=False,
    )
    assert any("oncology" in s.lower() and "onco regimen" in s.lower() for s in sugg)

    cache = _CatalogCache()
    cache.scopes = {"west_wing", "oncology", "baseline_v2"}
    assert detect_explicit_scope("Show patients from west_wing", cache) is True
    assert detect_explicit_scope("Show all patients", cache) is False


@pytest.mark.asyncio
async def test_patient_resolver_works_with_renamed_patient_table_and_columns():
    fake_conn = AsyncMock()
    fake_conn.fetchrow = AsyncMock(
        side_effect=[
            {"table_name": "subject_registry", "schema_name": "public", "is_active_col": True},
            {"src_table": "subject_location", "src_column": "subj_id", "dst_column": "id", "schema_name": "public", "addr_col": "town"},
        ]
    )
    fake_conn.fetch = AsyncMock(
        side_effect=[
            [
                {"column_name": "id", "role": "identifier", "is_pk": True},
                {"column_name": "subject_code", "role": "identifier", "is_pk": False},
                {"column_name": "given_name", "role": "name_part", "is_pk": False},
                {"column_name": "family_name", "role": "name_part", "is_pk": False},
            ],
            [
                {"pid": 42, "reg_val": "SUB-0042", "full_name": "Asha Kulkarni", "extra_loc": "Pune"}
            ],
        ]
    )
    fake_pool = MagicMock()
    fake_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=fake_conn)
    fake_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

    pii = PIITokenizer()
    pii.token_to_val["<PERSON_1>"] = "Asha Kulkarni"
    with (
        patch("app.conversation.patient_resolver.get_pool", new=AsyncMock(return_value=fake_pool)),
        patch("app.conversation.patient_resolver.get_readonly_pool", new=AsyncMock(return_value=fake_pool)),
    ):
        res = await resolve_patients_before_sql(pii, "Show records for <PERSON_1>")

    assert res.resolved_ids == [42]
    assert res.resolved_regs == ["SUB-0042"]
    assert "id=42" in (res.resolved_block or "")


def test_no_manufacturing_or_unrelated_titles_in_export_templates():
    export_dir = Path(__file__).resolve().parent.parent / "app" / "export"
    for p in export_dir.rglob("*.py"):
        text = p.read_text(encoding="utf-8", errors="ignore")
        assert "Manufacturing" not in text, f"Unrelated title 'Manufacturing' found in {p}"
