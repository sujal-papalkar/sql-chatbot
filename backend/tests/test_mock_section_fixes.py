"""Offline checks: lookup IDs shown by name, and partial answers. Names are made up."""
from time import perf_counter
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app import pipeline
from app.catalog.models import BuiltPrompt, CatalogColumn, CatalogFK, CatalogTable, RetrievalResult
from app.catalog.retrieval import _CatalogCache
from app.conversation.models import ConversationState
from app.core.auth import CurrentUser
from app.core.errors import GuardRejected, RepairExhausted
from app.llm.schemas import IntentResult, SQLGenerationResult, SQLQueryItem
from app.pii.guard import PIITokenizer
from app.sql import executor
from app.sql.projections import lookup_foreign_keys, missing_projections


def _table(name, kind, columns):
    return CatalogTable(
        table_name=name, schema_name="public", kind=kind,
        columns=[CatalogColumn(table_name=name, column_name=c, data_type="TEXT") for c in columns],
    )


CATALOG = {
    "gadget": _table("gadget", "table", ["id", "colour_id", "owner_id"]),
    "colour_master": _table("colour_master", "master", ["id", "name"]),
    "owner": _table("owner", "table", ["id", "name"]),
}
FKS = [
    CatalogFK(src_table="gadget", src_column="colour_id", dst_table="colour_master", dst_column="id"),
    CatalogFK(src_table="gadget", src_column="owner_id", dst_table="owner", dst_column="id"),
]
REQUIRED = {("gadget", "colour_id")}


def _missing(sql, required=REQUIRED):
    return missing_projections(sql, required, CATALOG, {}, lookups=lookup_foreign_keys(FKS, CATALOG))


def test_lookup_name_satisfies_required_foreign_key():
    sql = "SELECT g.id, c.name AS colour FROM gadget g LEFT JOIN colour_master c ON g.colour_id = c.id"
    assert _missing(sql) == set()


def test_array_lookup_aggregate_satisfies_required_foreign_key():
    sql = ("SELECT g.id, x.colour FROM gadget g LEFT JOIN LATERAL (SELECT STRING_AGG(c.name, ', ') AS colour "
           "FROM colour_master c WHERE c.id = ANY(g.colour_id)) x ON TRUE")
    assert _missing(sql) == set()


@pytest.mark.parametrize("sql", [
    "SELECT g.id FROM gadget g LEFT JOIN colour_master c ON g.colour_id = c.id",
    "SELECT g.id, c.name FROM gadget g CROSS JOIN colour_master c",
])
def test_name_must_be_selected_and_joined_through_the_key(sql):
    assert _missing(sql) == REQUIRED


def test_keys_to_ordinary_tables_are_unchanged():
    sql = "SELECT g.id, o.name FROM gadget g JOIN owner o ON g.owner_id = o.id"
    assert _missing(sql, {("gadget", "owner_id")}) == {("gadget", "owner_id")}


async def _run(monkeypatch, outcomes, count_target=None):
    items = [SQLQueryItem(title=f"Section {n}", sql="SELECT 1") for n in range(len(outcomes))]
    retrieval = RetrievalResult()
    results = [
        executor.ExecutedQueryResult(title=item.title, sql=item.sql, counts="records", columns=["label"],
                                     rows=[{"label": "kept"}]) if outcome is None else outcome
        for item, outcome in zip(items, outcomes)
    ]
    generated = SQLGenerationResult(status="ok", queries=items)
    monkeypatch.setattr(pipeline.settings, "openai_api_key", "")
    monkeypatch.setattr(pipeline, "link_spans", AsyncMock(return_value=pipeline.LinkingOutcome(status="ok")))
    monkeypatch.setattr(pipeline, "retrieve_schema", AsyncMock(return_value=retrieval))
    monkeypatch.setattr(pipeline, "prune_schema_candidates", AsyncMock(return_value=(retrieval, None)))
    monkeypatch.setattr(pipeline, "build_schema_prompt", lambda *a, **k: BuiltPrompt(schema_text="", token_count=0))
    monkeypatch.setattr(pipeline, "generate_sql_structured", AsyncMock(return_value=(generated, None, False)))
    monkeypatch.setattr(pipeline, "guard_repair_execute_verify", AsyncMock(side_effect=results))
    monkeypatch.setattr(pipeline, "_persist_turns", AsyncMock())
    monkeypatch.setattr(pipeline, "remember_validated_sql", AsyncMock())
    monkeypatch.setattr("app.learning.failure_capture.capture_failure", lambda **kwargs: None)
    user = CurrentUser("mock-user", "doctor")
    question = "Show gadget records"
    return await pipeline._run_chat_pipeline_inner(
        req=pipeline.ChatRequest(message=question), user=user, background_tasks=None, t_start=perf_counter(),
        repo=None, vault=None, state=ConversationState(id=uuid4(), user_id=user.user_id, role=user.role),
        cache=_CatalogCache(), snapshot_ver="test", pii=PIITokenizer(), safe_message=question,
        user_turn_id=uuid4(), asst_turn_id=uuid4(), plan=None, item=None,
        interpreted=(IntentResult(intent="data_query", standalone_question=question, count_target=count_target),
                     None, None, None),
        intent_ms=0,
    )


@pytest.mark.asyncio
async def test_failed_section_keeps_the_others_and_says_so(monkeypatch):
    response = await _run(monkeypatch, [None, RepairExhausted("x"), None])
    assert response.status == "partial"
    assert len(response.tables) == 2
    assert "could not be completed" in response.answer and "Section 1" in response.answer


@pytest.mark.asyncio
@pytest.mark.parametrize("outcomes", [
    [RepairExhausted("a"), RepairExhausted("b")],
    [None, GuardRejected("blocked")],
    [RepairExhausted("only")],
])
async def test_whole_answer_still_fails(monkeypatch, outcomes):
    response = await _run(monkeypatch, outcomes)
    assert response.status == "could_not_answer" and not response.tables
