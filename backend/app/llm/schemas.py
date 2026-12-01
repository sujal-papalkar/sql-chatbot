from typing import Literal
from pydantic import BaseModel, Field


class CarriedFilters(BaseModel):
    clinic: str | None = None
    include_inactive: bool = False
    include_missing: bool = False
    gender: str | None = None
    city: str | None = None
    date_range: str | None = None
    patient_id: int | None = None
    patient_reg: str | None = None
    extra_notes: str = ""


class SpanItem(BaseModel):
    raw: str
    normalized: str
    kind: Literal["entity_value", "schema_term", "filler"]
    value_type_hint: str | None = None
    match_scope: Literal["value", "group"] = "value"


class IntentResult(BaseModel):
    intent: Literal["data_query", "follow_up", "export", "clarification_answer", "meta", "out_of_scope"]
    standalone_question: str
    normalized_question: str = ""
    clarification_answer: str | None = None
    language: str = "en"
    spans: list[SpanItem] = Field(default_factory=list)
    carried_filters: CarriedFilters = Field(default_factory=CarriedFilters)
    count_target: Literal["patients", "records"] | None = None
    parts: int = 1
    export_format: Literal["pdf", "excel", "word"] | None = None
    confidence: float = 1.0


class SubQuestionItem(BaseModel):
    id: str
    question: str
    depends_on: list[str] = Field(default_factory=list)


class PlannerOutput(BaseModel):
    sub_questions: list[SubQuestionItem]


class SQLQueryItem(BaseModel):
    title: str
    sql: str
    counts: Literal["patients", "records"] = "records"


class SQLGenerationResult(BaseModel):
    status: Literal["ok", "needs_clarification", "out_of_scope"]
    clarification_question: str = ""
    clarification_field: str = ""
    clarification_options: list[str] = Field(default_factory=list)
    coverage_explanation: str = ""
    queries: list[SQLQueryItem] = Field(default_factory=list)


class SQLRepairResult(BaseModel):
    sql: str
    explanation: str = ""


class SchemaPrunerOutput(BaseModel):
    selected_tables: list[str] = Field(default_factory=list)
    reasoning: str = ""
