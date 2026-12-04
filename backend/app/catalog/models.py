from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


def is_narrative_field(name: str) -> bool:
    """Distinguish narrative fields from coded and master-data value sources."""
    words = set(name.casefold().replace("-", "_").split("_"))
    return bool(words & {"comment", "comments", "note", "notes", "remark", "remarks", "narrative", "freeform"})


class CatalogColumn(BaseModel):
    table_name: str
    column_name: str
    data_type: str
    role: Literal[
        "identifier", "name_part", "label", "category", "date",
        "measure", "contact", "address", "clinic_ref", "audit", "other",
        "id",
    ] = "category"
    value_indexable: bool = False
    is_nullable: bool | None = None
    is_pk: bool = False
    is_fk: bool = False
    is_array: bool = False
    is_sensitive: bool = False
    description: str = ""
    allowed_values: list[str] | None = None


class CatalogTable(BaseModel):
    table_name: str
    schema_name: str
    domain: str = "general"
    kind: Literal["table", "view", "master", "lookup", "patient_root", "security"] = "table"
    description: str = ""
    description_source: Literal["auto", "human", "llm"] = "auto"
    reviewed: bool = False
    business_rules: list[str] = Field(default_factory=list)
    display_columns: list[str] = Field(default_factory=list)
    is_active_col: bool = False
    twin_group: str | None = None
    row_count: int | None = None
    columns: list[CatalogColumn] = Field(default_factory=list)


class CatalogFK(BaseModel):
    src_table: str
    src_column: str
    dst_table: str
    dst_column: str
    is_one_to_many: bool = True
    # The source column is an ARRAY of target keys: join with `dst.col = ANY(src.col)`.
    is_array: bool = False


class CatalogExample(BaseModel):
    question: str
    sql: str
    tables: list[str] = Field(default_factory=list)
    score: float = 0.0


class RetrievedTable(BaseModel):
    table: CatalogTable
    score: float
    evidence: list[str] = Field(default_factory=list)


class RetrievalResult(BaseModel):
    tables: list[RetrievedTable] = Field(default_factory=list)
    join_instructions: list[str] = Field(default_factory=list)
    join_sql_clauses: list[str] = Field(default_factory=list)
    examples: list[CatalogExample] = Field(default_factory=list)
    confidence: float = 0.0
    needs_clarification: bool = False
    clarification_options: list[str] = Field(default_factory=list)
    latency_ms: int = 0
    vector_disabled: bool = False


class BuiltPrompt(BaseModel):
    schema_text: str
    token_count: int
    included_tables: list[str] = Field(default_factory=list)
    included_columns: dict[str, list[str]] = Field(default_factory=dict)
    included_relationships: list[str] = Field(default_factory=list)
    reviewed_rule_tables: list[str] = Field(default_factory=list)
    dropped_for_budget: list[str] = Field(default_factory=list)
