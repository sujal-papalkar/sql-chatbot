from types import SimpleNamespace

import pytest

from app.catalog.joins import select_join_context
from app.catalog.models import CatalogColumn, CatalogFK, CatalogTable, RetrievalResult, RetrievedTable
from app.catalog.prompt_builder import build_schema_prompt
from app.sql.generator import llm_client, prune_schema_candidates


def _fixture():
    columns = {
        "order_items": ["order_id"],
        "orders": ["id", "customer_id"],
        "customers": ["id", "region"],
        "unrelated": ["id"],
    }
    tables = {
        name: CatalogTable(
            table_name=name,
            schema_name="public",
            columns=[
                CatalogColumn(table_name=name, column_name=column, data_type="text")
                for column in names
            ],
        )
        for name, names in columns.items()
    }
    relationships = [
        CatalogFK(src_table="order_items", src_column="order_id", dst_table="orders", dst_column="id"),
        CatalogFK(src_table="orders", src_column="customer_id", dst_table="customers", dst_column="id"),
    ]
    return tables, relationships


def test_table_budget_keeps_bridge_and_predicates_together():
    tables, relationships = _fixture()
    kwargs = dict(allowed_tables=set(tables), patient_root="", view_names=set())
    selected, joins, _ = select_join_context(
        ["order_items", "customers", "unrelated"], relationships, limit=3, **kwargs,
    )
    assert selected == ["order_items", "customers", "orders"]
    assert len(joins) == 2
    assert all("at most one target" in join for join in joins)

    selected, joins, _ = select_join_context(
        ["order_items", "customers"], relationships, limit=2, **kwargs,
    )
    assert selected == ["order_items"]
    assert joins == []


@pytest.mark.parametrize("available_bridge", [True, False])
def test_pruner_restores_bridge_only_inside_catalog_scope(monkeypatch, available_bridge):
    tables, relationships = _fixture()
    if not available_bridge:
        del tables["orders"]
    retrieval = RetrievalResult(tables=[
        RetrievedTable(table=tables[name], score=score)
        for name, score in [("order_items", 0.9), ("customers", 0.8), ("unrelated", 0.7)]
    ])

    async def choose_endpoints(**kwargs):
        return SimpleNamespace(selected_tables=["order_items", "customers"]), None

    monkeypatch.setattr(llm_client, "parse_structured", choose_endpoints)
    pruning = prune_schema_candidates(
        original_question="Orders by customer region",
        normalized_question="Orders by customer region",
        retrieval=retrieval,
        max_tables=2,
        fks=relationships,
        catalog_tables=tables,
    )
    # The mocked LLM completes inline, so this test needs no socket-based event loop.
    with pytest.raises(StopIteration) as completed:
        pruning.send(None)
    result, _ = completed.value.value
    prompt = build_schema_prompt("Orders by customer region", result, token_budget=500)
    assert set(prompt.included_tables) == (
        {"order_items", "customers", "orders"} if available_bridge else {"order_items", "customers"}
    )
    assert ("`orders`.customer_id = `customers`.id" in prompt.schema_text) == available_bridge


def test_distinct_relationships_between_same_tables_are_visible():
    tables, relationships = _fixture()
    relationships.append(CatalogFK(
        src_table="orders", src_column="billing_customer_id",
        dst_table="customers", dst_column="id",
    ))
    _, joins, _ = select_join_context(
        ["customers", "orders"], relationships,
        allowed_tables=set(tables), patient_root="", view_names=set(), limit=2,
    )
    assert len(joins) == 2
    assert any(".billing_customer_id" in join for join in joins)
    assert all("can multiply customers rows" in join for join in joins)



def test_pruning_preserves_resolved_endpoint_and_column():
    tables, relationships = _fixture()
    retrieval = RetrievalResult(tables=[
        RetrievedTable(table=tables["order_items"], score=0.9),
        RetrievedTable(table=tables["customers"], score=0.2),
    ])
    pruning = prune_schema_candidates(
        original_question="Count customers by region", normalized_question="Count customers by region",
        retrieval=retrieval, max_tables=1, fks=relationships, catalog_tables=tables,
        required_tables=("customers",),
    )
    with pytest.raises(StopIteration) as completed:
        pruning.send(None)
    result, meta = completed.value.value
    assert meta is None
    assert [item.table.table_name for item in result.tables] == ["customers"]
    built = build_schema_prompt("Count customers by region", result, required_fields={("customers", "region")})
    assert "region" in built.schema_text
