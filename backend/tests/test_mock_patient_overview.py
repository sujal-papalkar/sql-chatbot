"""Offline checks for prepared patient-record queries. Source names are made up."""
from unittest.mock import AsyncMock

import pytest

from app.catalog.models import CatalogColumn, CatalogFK, CatalogTable
from app.sql import patient_overview as overview


@pytest.mark.parametrize("question,expected", [
    ("Provide the medical details of <PERSON_1>.", True),
    ("show me the complete clinical record of patient <PERSON_2>", True),
    ("full profile for <REG_ID_1>", True),
    ("what is the marital status of <PERSON_1>", False),
    ("give me the details of patient <PERSON_1>", True),
    ("give me details for <PERSON_2>", True),
    ("diagnosis details of <PERSON_1>", False),
    ("medical history of allergies for <PERSON_1>", False),
    ("current medical medications of <PERSON_1>", False),
])
def test_only_whole_record_requests_match(question, expected):
    assert overview.is_overview_request(question) is expected


def _table(name, columns, kind="table"):
    return CatalogTable(
        table_name=name, schema_name="s", kind=kind,
        columns=[CatalogColumn(table_name=name, column_name=c, data_type="TEXT", is_sensitive=c == "secret")
                 for c in columns],
    )


CATALOG = {
    "north_baseline_sleep": _table("north_baseline_sleep", ["id", "patient_id", "is_active", "mood_id", "hours", "secret", "other_id"]),
    "north_visit_sleep": _table("north_visit_sleep", ["patient_id", "hours"]),
    "mood_master": _table("mood_master", ["id", "name"], "master"),
    "v_patient_summary": _table("v_patient_summary", ["patient_id", "city"], "view"),
}
FKS = [CatalogFK(src_table="north_baseline_sleep", src_column="mood_id", dst_table="mood_master", dst_column="id")]


def test_sections_follow_catalog_structure():
    sections = overview.build_sections(7, CATALOG, FKS, None)
    assert [s.table for s in sections] == ["v_patient_summary", "north_baseline_sleep"]
    sql = sections[1].sql
    assert "l3.name AS mood" in sql and "t.hours" in sql
    assert "secret" not in sql and "other_id" not in sql
    assert "t.patient_id = 7 AND t.is_active = TRUE" in sql


@pytest.mark.asyncio
async def test_empty_sources_skipped_and_empty_columns_dropped(monkeypatch):
    sections = overview.build_sections(7, CATALOG, FKS, None)
    query = AsyncMock(side_effect=[(["section"], [{"section": 1}]), (["mood", "hours"], [{"mood": None, "hours": 6}])])
    monkeypatch.setattr(overview, "run_readonly_query", query)
    monkeypatch.setattr(overview, "validate_and_rewrite_sql", lambda sql, **kwargs: sql)
    found, failed = await overview.run_sections(sections, 7)
    assert failed == [] and [r.columns for r in found] == [["hours"]]
    answer, status = overview.describe_overview(found, ["Other"])
    assert status == "partial" and "6" not in answer
