from unittest.mock import AsyncMock

import asyncpg
import pytest

from app.catalog.models import BuiltPrompt
from app.core.errors import GuardRejected, RepairExhausted
from app.llm.schemas import SQLQueryItem, SQLRepairResult
from app.pii.guard import PIITokenizer
from app.sql import executor
from app.sql.guard import SQLGuardError


async def execute_candidate(sql, **kwargs):
    return await executor.guard_repair_execute_verify(
        query_item=SQLQueryItem(title="Test", sql=sql),
        standalone_question="Count patients",
        built_prompt=BuiltPrompt(schema_text="", token_count=0),
        pii=PIITokenizer(),
        role="doctor",
        catalog_tables={},
        one_to_many_tables=set(),
        security_tables=set(),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_sql_error_repairs_then_verifies_live_result(monkeypatch):
    query = AsyncMock(side_effect=[asyncpg.UndefinedColumnError("private details"), (["count"], [{"count": 0}])])
    repair = AsyncMock(return_value=(SQLRepairResult(sql="SELECT COUNT(*) AS count FROM patient_master"), None))
    monkeypatch.setattr(executor, "run_readonly_query", query)
    monkeypatch.setattr(executor, "repair_sql", repair)
    from app.llm.schemas import SQLIntentReview
    review = AsyncMock(return_value=(SQLIntentReview(verdict="matches", issue="none"), None))
    monkeypatch.setattr(executor.llm_client, "parse_structured", review)
    result = await execute_candidate("SELECT missing FROM patient_master")
    assert result.rows == [{"count": 0}]
    assert query.await_count == 2
    assert repair.await_args.kwargs["error_message"] == "Missing column"
    review.assert_awaited_once()


@pytest.mark.asyncio
async def test_authorization_failure_stops_without_repair(monkeypatch):
    def reject(*args, **kwargs):
        raise SQLGuardError("Access denied")

    repair = AsyncMock()
    query = AsyncMock()
    monkeypatch.setattr(executor, "validate_and_rewrite_sql", reject)
    monkeypatch.setattr(executor, "run_readonly_query", query)
    monkeypatch.setattr(executor, "repair_sql", repair)
    with pytest.raises(GuardRejected):
        await execute_candidate("SELECT id FROM patient_master")
    repair.assert_not_awaited()
    query.assert_not_awaited()


@pytest.mark.asyncio
async def test_correction_budget_is_enforced(monkeypatch):
    query = AsyncMock(side_effect=asyncpg.UndefinedColumnError("private details"))
    repair = AsyncMock(return_value=(SQLRepairResult(sql="SELECT other_missing FROM patient_master"), None))
    monkeypatch.setattr(executor.settings, "sql_correction_attempts", 1)
    monkeypatch.setattr(executor, "run_readonly_query", query)
    monkeypatch.setattr(executor, "repair_sql", repair)
    from app.llm.schemas import SQLIntentReview
    monkeypatch.setattr(executor.llm_client, "parse_structured", AsyncMock(
        return_value=(SQLIntentReview(verdict="matches", issue="none"), None),
    ))
    with pytest.raises(RepairExhausted):
        await execute_candidate("SELECT missing FROM patient_master")
    assert query.await_count == 2
    assert repair.await_count == 1



def test_persistent_cache_rejects_queries_with_values():
    from app.sql.generator import _constant_free_template

    assert _constant_free_template("SELECT COUNT(*) AS total FROM public.patient_master")
    assert not _constant_free_template("SELECT patient_id FROM public.patient_master WHERE patient_id = 123")
    assert not _constant_free_template("SELECT patient_id FROM public.patient_master WHERE name = 'token'")
    assert not _constant_free_template("SELECT patient_id FROM public.patient_master WHERE patient_id = $1")



@pytest.mark.asyncio
async def test_turn_graph_protects_question_before_answer(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from app import pipeline
    from app.core.auth import CurrentUser

    conversation = SimpleNamespace(id=uuid4(), resolved_entities={}, pending_action=None)
    response = pipeline.ChatResponse(
        conversation_id=conversation.id, turn_id=uuid4(), question="A question", answer="Verified",
    )
    repo = SimpleNamespace(get_or_create_conversation=AsyncMock(return_value=conversation))
    tokenizer = SimpleNamespace(tokenize_text=lambda _: "<PERSON_1>", token_to_val={})
    vault = SimpleNamespace(load_tokenizer=AsyncMock(return_value=tokenizer))
    cache = SimpleNamespace(version="snapshot", patient_root="patient_master", synonyms={}, tables={})
    answer = AsyncMock(return_value=response)
    monkeypatch.setattr(pipeline, "ConversationRepo", lambda: repo)
    monkeypatch.setattr(pipeline, "PIIVaultStore", lambda: vault)
    monkeypatch.setattr(pipeline, "_ensure_cache_loaded", AsyncMock(return_value=cache))
    monkeypatch.setattr(pipeline, "_get_known_names", AsyncMock(return_value=set()))
    interpreted = AsyncMock(return_value=("intent result", None, None, None))
    monkeypatch.setattr(pipeline, "classify_intent", interpreted)
    monkeypatch.setattr(pipeline, "_run_chat_pipeline_inner", answer)

    user = CurrentUser("workflow-test", "doctor", allowed_clinic_ids=[12])
    result = await pipeline.run_chat_pipeline(req=pipeline.ChatRequest(message="A person's name"), user=user)
    assert result == response
    assert interpreted.await_args.kwargs["safe_message"] == "<PERSON_1>"
    assert answer.await_args.kwargs["safe_message"] == "<PERSON_1>"
    assert answer.await_args.kwargs["user"].allowed_clinic_ids == [12]
    assert repo.get_or_create_conversation.await_args.kwargs["title"] == "Clinical query"
    assert answer.await_count == 1
    assert repo.get_or_create_conversation.await_count == 1



def test_patient_filter_must_be_required_for_the_whole_where_clause():
    from app.catalog.models import CatalogColumn, CatalogTable
    from app.sql.guard import SQLSchemaError, validate_and_rewrite_sql

    table = CatalogTable(
        table_name="patient_master", schema_name="public", kind="patient_root",
        columns=[CatalogColumn(table_name="patient_master", column_name="id", data_type="int", is_pk=True)],
    )
    context = dict(
        role="doctor", catalog_tables={"patient_master": table}, one_to_many_tables=set(),
        required_patient_id=7, patient_root="patient_master",
    )
    sql = validate_and_rewrite_sql("SELECT p.id FROM patient_master p WHERE p.id = 7", **context)
    assert "p.id = 7" in sql
    with pytest.raises(SQLSchemaError):
        validate_and_rewrite_sql("SELECT p.id FROM patient_master p", **context)
    with pytest.raises(SQLSchemaError):
        validate_and_rewrite_sql("SELECT p.id FROM patient_master p WHERE p.id = 8", **context)


def test_conversation_scope_rejects_changed_or_unrecorded_clinics(monkeypatch):
    from app.core.auth import conversation_scope_matches
    from app.core.config import settings

    monkeypatch.setattr(settings, "app_env", "production")
    assert conversation_scope_matches([1, 2], [2, 1])
    assert not conversation_scope_matches([1, 2], [1])
    assert not conversation_scope_matches(None, [])



@pytest.mark.asyncio
async def test_uncertain_semantic_review_prevents_execution(monkeypatch):
    from app.llm.schemas import SQLIntentReview

    query = AsyncMock()
    review = AsyncMock(return_value=(SQLIntentReview(verdict="uncertain", issue="filters"), None))
    monkeypatch.setattr(executor, "run_readonly_query", query)
    monkeypatch.setattr(executor.llm_client, "parse_structured", review)

    with pytest.raises(RepairExhausted):
        await execute_candidate("SELECT id FROM patient_master", review_intent=True)
    review.assert_awaited_once()
    query.assert_not_awaited()



@pytest.mark.asyncio
async def test_periodic_refresh_skips_when_another_worker_holds_lock(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from app.catalog import builder

    conn = SimpleNamespace(fetchval=AsyncMock(return_value=False), fetch=AsyncMock())

    @asynccontextmanager
    async def acquire():
        yield conn

    @asynccontextmanager
    async def transaction():
        yield

    conn.transaction = transaction
    monkeypatch.setattr(builder, "get_pool", AsyncMock(return_value=SimpleNamespace(acquire=acquire)))

    assert not await builder.refresh_catalog_values(minimum_interval=300)
    conn.fetchval.assert_awaited_once()
    conn.fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_periodic_refresh_respects_recent_worker_timestamp(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from app.catalog import builder

    conn = SimpleNamespace(fetchval=AsyncMock(side_effect=[True, True]), fetch=AsyncMock())

    @asynccontextmanager
    async def acquire():
        yield conn

    @asynccontextmanager
    async def transaction():
        yield

    conn.transaction = transaction
    monkeypatch.setattr(builder, "get_pool", AsyncMock(return_value=SimpleNamespace(acquire=acquire)))

    assert not await builder.refresh_catalog_values(minimum_interval=300)
    assert conn.fetchval.await_count == 2
    conn.fetch.assert_not_awaited()



@pytest.mark.asyncio
async def test_semantic_cache_requires_affirmative_review(monkeypatch):
    from app.llm.schemas import SQLGenerationResult, SQLIntentReview
    from app.sql import generator

    candidate = SQLGenerationResult(status="ok", queries=[SQLQueryItem(title="Count", sql="SELECT count(*) FROM patient_master")])
    expected_meta = object()
    reviewer = AsyncMock(side_effect=[
        (SQLIntentReview(verdict="uncertain", issue="population"), expected_meta),
        (SQLIntentReview(verdict="matches", issue="none"), expected_meta),
    ])
    monkeypatch.setattr(generator.llm_client, "parse_structured", reviewer)
    context = BuiltPrompt(schema_text="patient_master", token_count=1)
    assert await generator._review_cached_intent("Count patients", "Count patients", context, candidate) is None
    assert await generator._review_cached_intent("Count patients", "Count patients", context, candidate) is expected_meta



@pytest.mark.asyncio
async def test_generated_question_reaches_response_publication(monkeypatch):
    from time import perf_counter
    from uuid import uuid4

    from app import pipeline
    from app.catalog.linking import LinkingOutcome
    from app.catalog.models import RetrievalResult
    from app.catalog.retrieval import _CatalogCache
    from app.conversation.models import ConversationState
    from app.core.auth import CurrentUser
    from app.llm.schemas import IntentResult, SQLGenerationResult

    question = "How many clinic records are available?"
    user = CurrentUser("graph-test", "doctor")
    conversation = ConversationState(id=uuid4(), user_id=user.user_id, role=user.role)
    item = SQLQueryItem(title="Clinic records", sql="SELECT count(*) AS total FROM clinic_master")
    generated = SQLGenerationResult(status="ok", queries=[item])
    retrieval = RetrievalResult()
    result = executor.ExecutedQueryResult(
        title=item.title, sql=item.sql, counts="records", columns=["total"], rows=[{"total": 3}],
    )
    monkeypatch.setattr(pipeline.settings, "openai_api_key", "")
    monkeypatch.setattr(pipeline, "link_spans", AsyncMock(return_value=LinkingOutcome(status="ok")))
    monkeypatch.setattr(pipeline, "retrieve_schema", AsyncMock(return_value=retrieval))
    monkeypatch.setattr(pipeline, "prune_schema_candidates", AsyncMock(return_value=(retrieval, None)))
    monkeypatch.setattr(
        pipeline, "build_schema_prompt", lambda *args, **kwargs: BuiltPrompt(schema_text="", token_count=0),
    )
    monkeypatch.setattr(pipeline, "generate_sql_structured", AsyncMock(return_value=(generated, None, False)))
    monkeypatch.setattr(pipeline, "guard_repair_execute_verify", AsyncMock(return_value=result))
    persist = AsyncMock()
    monkeypatch.setattr(pipeline, "_persist_turns", persist)

    response = await pipeline._run_chat_pipeline_inner(
        req=pipeline.ChatRequest(message=question), user=user, background_tasks=None,
        t_start=perf_counter(), repo=None, vault=None, state=conversation, cache=_CatalogCache(),
        snapshot_ver="test", pii=PIITokenizer(), safe_message=question,
        user_turn_id=uuid4(), asst_turn_id=uuid4(), plan=None, item=None,
        interpreted=(IntentResult(intent="data_query", standalone_question=question), None, None, None),
        intent_ms=0,
    )

    assert response.status == "ok"
    assert response.tables[0]["rows"] == [{"total": 3}]
    persist.assert_awaited_once()



def test_model_generated_clinic_template_can_only_bind_the_verified_filter():
    from app.sql.generator import _clinic_template, _valid_clinic_template

    raw = "SELECT COUNT(*) FROM v_visit_all WHERE clinic_name = 'DWC'"
    template = _clinic_template(raw, "DWC")
    assert template and "clinic_name = $1" in template
    assert "DWC" not in template
    assert _valid_clinic_template(template)
    assert _clinic_template(raw, "RAC") is None
    assert _clinic_template(raw + " AND patient_id = 17", "DWC") is None
    assert not _valid_clinic_template("SELECT patient_id FROM v_visit_all WHERE patient_id = $1")


@pytest.mark.asyncio
async def test_schema_reconciliation_skips_unchanged_catalog(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from app.catalog import builder

    conn = SimpleNamespace(fetchval=AsyncMock(side_effect=[True, "fingerprint"]), execute=AsyncMock())

    @asynccontextmanager
    async def acquire():
        yield conn

    monkeypatch.setattr(builder, "get_pool", AsyncMock(return_value=SimpleNamespace(acquire=acquire)))
    monkeypatch.setattr(builder, "_schema_fingerprint", AsyncMock(return_value="fingerprint"))
    rebuild = AsyncMock()
    monkeypatch.setattr(builder, "build_catalog", rebuild)

    assert not await builder.reconcile_catalog_schema()
    rebuild.assert_not_awaited()
    conn.execute.assert_awaited_once()



def test_grounded_field_cannot_be_replaced_by_unrelated_section():
    from app.sql.executor import _omitted_grounded_fields

    fields = {("clinical_diagnoses", "system")}
    assert _omitted_grounded_fields("SELECT m.pathway FROM medications m", fields) == fields
    assert not _omitted_grounded_fields(
        "SELECT d.label FROM clinical_diagnoses d WHERE d.system = 'example'", fields,
    )



def test_combined_count_rejects_grouping_that_changes_grain():
    from app.sql.executor import _has_combined_count_shape

    assert _has_combined_count_shape("SELECT COUNT(DISTINCT subject_id) FROM encounters")
    assert not _has_combined_count_shape("SELECT COUNT(DISTINCT subject_id) FROM encounters GROUP BY subject_id")
    assert not _has_combined_count_shape("SELECT subject_id FROM encounters")



def test_independent_inner_join_is_flagged_for_semantic_review():
    from app.catalog.models import CatalogColumn, CatalogTable
    from app.sql.executor import _has_independent_section_join

    catalog = {
        name: CatalogTable(
            table_name=name, schema_name="public", kind="table",
            columns=[CatalogColumn(table_name=name, column_name="patient_id", data_type="int")],
        )
        for name in ("facts_a", "facts_b")
    }
    sql = "SELECT a.patient_id FROM facts_a a JOIN facts_b b ON a.patient_id = b.patient_id"
    assert _has_independent_section_join(sql, catalog, [])
    assert not _has_independent_section_join(sql.replace(" JOIN ", " LEFT JOIN "), catalog, [])



@pytest.mark.asyncio
async def test_grounded_empty_result_is_reviewed_and_preserved(monkeypatch):
    from app.llm.schemas import SQLIntentReview

    query = AsyncMock(return_value=(["total"], [{"total": 0}]))
    review = AsyncMock(return_value=(SQLIntentReview(verdict="matches", issue="none"), None))
    monkeypatch.setattr(executor, "run_readonly_query", query)
    monkeypatch.setattr(executor.llm_client, "parse_structured", review)
    result = await execute_candidate(
        "SELECT COUNT(*) AS total FROM facts f WHERE f.code = 'example'",
        required_fields={("facts", "code")},
    )
    assert result.rows == [{"total": 0}]
    query.assert_awaited_once()
    review.assert_awaited_once()


def test_context_expansion_is_bounded_and_fails_closed():
    from app.catalog.retrieval import context_route

    assert context_route(missing=("visit date",), expansions=0, limit=1, ambiguous=False) == "expand"
    assert context_route(missing=("visit date",), expansions=1, limit=1, ambiguous=False) == "uncovered"
    assert context_route(missing=(), expansions=1, limit=1, ambiguous=False) == "continue"


def test_provider_budget_resets_and_enforces_turn_limits():
    from app.llm.budget import ProviderBudget, current_budget, provider_budget
    from app.core.errors import BudgetExhausted

    budget = ProviderBudget(max_calls=2, max_tokens=100)
    with provider_budget(budget):
        assert current_budget.get() is budget
        budget.reserve()
        budget.tokens = 100
        with pytest.raises(BudgetExhausted):
            budget.reserve()
    assert current_budget.get() is None
    assert budget.calls == 1


@pytest.mark.asyncio
async def test_unchanged_correction_stops_without_reexecuting(monkeypatch):
    query = AsyncMock(side_effect=asyncpg.UndefinedColumnError("private"))
    repair = AsyncMock(return_value=(SQLRepairResult(sql="select missing from patient_master"), None))
    monkeypatch.setattr(executor, "run_readonly_query", query)
    monkeypatch.setattr(executor, "repair_sql", repair)
    with pytest.raises(RepairExhausted, match="same candidate"):
        await execute_candidate("SELECT missing FROM patient_master")
    query.assert_awaited_once()
    repair.assert_awaited_once()
