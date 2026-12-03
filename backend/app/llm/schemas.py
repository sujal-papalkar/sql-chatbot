from typing import Literal
from pydantic import BaseModel, Field, PrivateAttr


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


class QuerySection(BaseModel):
    entity: str
    requested_fields: list[str] = Field(default_factory=list)
    record_scope: Literal["baseline", "visit"] | None = None
    clinic_scope: Literal["combined", "single"] | None = None
    record_match: Literal["present", "absent", "undocumented"] | None = None
    standalone_question: str = ""


class IntentResult(BaseModel):
    intent: Literal["data_query", "follow_up", "export", "clarification_answer", "meta", "out_of_scope"]
    standalone_question: str
    normalized_question: str = ""
    clarification_answer: str | None = None
    language: str = "en"
    spans: list[SpanItem] = Field(default_factory=list)
    carried_filters: CarriedFilters = Field(default_factory=CarriedFilters)
    count_target: Literal["patients", "records"] | None = None
    count_grouping: Literal["combined", "grouped"] | None = None
    parts: int = 1
    sections: list[QuerySection] = Field(default_factory=list)
    independent_sections: bool = False
    export_format: Literal["pdf", "excel", "word"] | None = None
    confidence: float = 1.0


class SubQuestionItem(BaseModel):
    id: str
    question: str
    depends_on: list[str] = Field(default_factory=list)


class PlannerOutput(BaseModel):
    sub_questions: list[SubQuestionItem]


class SQLQueryItem(BaseModel):
    _parameters: tuple[str, ...] = PrivateAttr(default=())
    title: str
    sql: str
    counts: Literal["patients", "records"] = "records"


class SQLGenerationResult(BaseModel):
    _cache_key: str | None = PrivateAttr(default=None)
    _semantic_key: str | None = PrivateAttr(default=None)
    _cache_clinic: str | None = PrivateAttr(default=None)
    status: Literal["ok", "needs_clarification", "out_of_scope"]
    clarification_question: str = ""
    clarification_field: str = ""
    clarification_options: list[str] = Field(default_factory=list)
    coverage_explanation: str = ""
    queries: list[SQLQueryItem] = Field(default_factory=list)


class SQLIntentReview(BaseModel):
    verdict: Literal["matches", "mismatch", "uncertain"]
    issue: Literal["none", "population", "filters", "time_range", "aggregation", "output_fields", "join_grain"]


class SQLRepairResult(BaseModel):
    sql: str
    explanation: str = ""


class SchemaPrunerOutput(BaseModel):
    selected_tables: list[str] = Field(default_factory=list)
    reasoning: str = ""
