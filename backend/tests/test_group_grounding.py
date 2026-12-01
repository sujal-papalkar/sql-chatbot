import pytest

from app.catalog import linking
from app.catalog.models import CatalogColumn, CatalogTable, RetrievalResult, RetrievedTable
from app.catalog.prompt_builder import build_schema_prompt
from app.llm.schemas import SpanItem


def test_broad_concept_does_not_bind_to_a_child_value(monkeypatch):
    async def weights(version):
        return {}

    async def search(phrase, **kwargs):
        return [
            linking.LinkCandidate("Road bike", "road bike", "products", "product_type", "product", "value", 0.99),
            linking.LinkCandidate("Bicycles", "bicycles", "products", "product_group", "product", "value", 0.91),
        ]

    monkeypatch.setattr(linking, "get_idf_weights", weights)
    monkeypatch.setattr(linking, "unified_search", search)
    operation = linking.link_spans(spans=[
        SpanItem(raw="bicycles", normalized="bicycles", kind="entity_value", match_scope="group"),
    ])
    with pytest.raises(StopIteration) as completed:
        operation.send(None)
    outcome = completed.value.value
    assert not outcome.resolved_values
    assert not outcome.ask_options
    assert outcome.schema_evidence_tables == ["products"]
    assert [candidate.value for candidate in outcome.group_terms[0][1]] == ["Road bike", "Bicycles"]


def test_group_prompt_only_exposes_values_from_visible_columns():
    products = CatalogTable(
        table_name="products", schema_name="public",
        columns=[
            CatalogColumn(table_name="products", column_name="product_group", data_type="text"),
            CatalogColumn(table_name="products", column_name="hidden", data_type="text", is_sensitive=True),
        ],
    )
    prompt = build_schema_prompt(
        "List bicycles", RetrievalResult(tables=[RetrievedTable(table=products, score=1)]),
        group_terms=[("bicycles", [
            ("products", "product_group", "Bicycles"),
            ("products", "hidden", "Hidden value"),
            ("other", "product_group", "Other value"),
        ])],
    )
    assert "all_members" in prompt.schema_text
    assert "products.product_group" in prompt.schema_text
    assert "Hidden value" not in prompt.schema_text
    assert "Other value" not in prompt.schema_text
