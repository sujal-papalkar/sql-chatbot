"""Offline checks with a fake model client; no request leaves the machine. Names are made up."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.catalog.models import CatalogColumn, CatalogTable, RetrievalResult, RetrievedTable
from app.catalog.requirements import cover_query_sections
from app.core.config import settings
from app.llm.client import llm_client
from app.llm.schemas import QuerySection, SQLIntentReview
from app.pipeline import drop_scope_word_links
from app.sql.executor import _CORRECTABLE_DB_ERRORS, strip_grouping_null_filters


def _fake_client(monkeypatch):
    parsed = SQLIntentReview(verdict="matches", issue="none")
    response = SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed))])
    parse = AsyncMock(return_value=response)
    fake = SimpleNamespace(beta=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=parse))))
    monkeypatch.setattr(llm_client, "_get_client", lambda: fake)
    return parse


async def _review():
    await llm_client.parse_structured(
        task="intent", system_prompt="s", user_prompt="u", response_model=SQLIntentReview, max_tokens=120,
    )


@pytest.mark.asyncio
async def test_gpt6_call_gets_reasoning_headroom(monkeypatch):
    parse = _fake_client(monkeypatch)
    monkeypatch.setattr(settings, "intent_model", "gpt-6-luna")
    monkeypatch.setattr(settings, "review_model", "")
    await _review()
    sent = parse.await_args.kwargs
    assert sent["model"] == "gpt-6-luna"
    assert sent["max_completion_tokens"] == 120 + settings.llm_reasoning_headroom_tokens
    assert "temperature" not in sent and "max_tokens" not in sent


@pytest.mark.asyncio
async def test_older_model_keeps_original_limits(monkeypatch):
    parse = _fake_client(monkeypatch)
    monkeypatch.setattr(settings, "intent_model", "gpt-4o-mini")
    monkeypatch.setattr(settings, "review_model", "")
    await _review()
    assert parse.await_args.kwargs["max_tokens"] == 120


@pytest.mark.asyncio
async def test_review_model_overrides_only_when_set(monkeypatch):
    parse = _fake_client(monkeypatch)
    monkeypatch.setattr(settings, "review_model", "gpt-6-other")
    await _review()
    assert parse.await_args.kwargs["model"] == "gpt-6-other"


@pytest.mark.parametrize("sql", [
    "SELECT a.kind, COUNT(*) FROM thing a WHERE a.kind IS NOT NULL GROUP BY a.kind",
    "SELECT a.kind, COUNT(*) FROM thing a WHERE a.flag = TRUE AND NOT a.kind IS NULL GROUP BY a.kind",
])
def test_breakdown_keeps_empty_group(sql):
    out, removed = strip_grouping_null_filters(sql, "Count things by kind")
    assert removed == ["kind IS NOT NULL"] and "NULL" not in out.upper()


@pytest.mark.parametrize("sql,question", [
    ("SELECT a.kind, COUNT(*) FROM thing a WHERE a.kind IS NOT NULL GROUP BY a.kind", "Count things with a recorded kind"),
    ("SELECT COUNT(*) FROM thing a WHERE a.kind IS NOT NULL", "Count things"),
    ("SELECT a.kind, COUNT(*) FROM thing a WHERE a.other IS NOT NULL GROUP BY a.kind", "Count things by kind"),
    ("SELECT a.kind, COUNT(*) FROM thing a WHERE a.kind IS NULL GROUP BY a.kind", "Count things by kind"),
    ("SELECT a.kind, COUNT(*) FROM thing a WHERE a.kind IS NOT NULL OR a.flag GROUP BY a.kind", "Count things by kind"),
])
def test_other_null_filters_survive(sql, question):
    assert strip_grouping_null_filters(sql, question) == (sql, [])


def test_invalid_column_reference_is_repairable():
    assert "42P10" in _CORRECTABLE_DB_ERRORS


def test_only_scope_word_links_are_dropped():
    scope = SimpleNamespace(target_column="stage", resolved_value="Baseline")
    other_stage = SimpleNamespace(target_column="stage", resolved_value="visit")
    label = SimpleNamespace(target_column="label", resolved_value="baseline")
    assert drop_scope_word_links([scope, other_stage, label], "baseline") == [other_stage, label]
    assert drop_scope_word_links([scope], None) == [scope]


def _source(name, kind, columns):
    return CatalogTable(
        table_name=name, schema_name="public", kind=kind,
        columns=[CatalogColumn(table_name=name, column_name=c, data_type="TEXT") for c in columns],
    )


@pytest.mark.parametrize("clinic_scope", ["single", "combined"])
def test_derived_spelling_and_stored_value_cover_a_unified_view(clinic_scope):
    eligible = {
        "v_inspection_all": _source("v_inspection_all", "view", ("person_id", "stage", "family")),
        "north_baseline_botany_inspection": _source("north_baseline_botany_inspection", "table", ("person_id",)),
        "north_baseline_inspection": _source("north_baseline_inspection", "table", ("person_id",)),
        "south_baseline_inspection": _source("south_baseline_inspection", "table", ("person_id",)),
    }
    for name in ("north_baseline_inspection", "south_baseline_inspection"):
        eligible[name].schema_name = name.split("_")[0]
    retrieved = RetrievalResult(tables=[
        RetrievedTable(table=eligible["v_inspection_all"], score=1.2, evidence=["value:botany"]),
    ])
    section = QuerySection(entity="botanic inspections", record_scope="baseline", clinic_scope=clinic_scope)
    views = {"v_inspection_all": {"north_baseline_inspection", "south_baseline_inspection"}}
    coverage = cover_query_sections(retrieved, [section], eligible, views)[1]
    assert coverage.missing == ()
    assert "v_inspection_all" in coverage.table_pins


def test_unrelated_entity_is_still_missing():
    eligible = {"v_inspection_all": _source("v_inspection_all", "view", ("person_id",))}
    section = QuerySection(entity="rainfall")
    assert cover_query_sections(RetrievalResult(tables=[]), [section], eligible)[1].missing == ("rainfall",)
