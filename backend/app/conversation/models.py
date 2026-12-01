from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, Field

from app.llm.schemas import CarriedFilters


class PendingOption(BaseModel):
    label: str
    value: str
    meta: dict[str, Any] = Field(default_factory=dict)


class PendingAction(BaseModel):
    type: Literal["offer_export", "confirm_patient", "clarify_table", "confirm_value", "clarify_query"]
    options: list[PendingOption] = Field(default_factory=list)
    question_ref: str = ""
    clarification_question: str = ""
    clarification_field: str = ""
    clarification_answers: dict[str, str] = Field(default_factory=dict)
    expires_at: datetime


class Turn(BaseModel):
    id: uuid.UUID
    conversation_id: uuid.UUID
    idx: int
    role: Literal["user", "assistant"]
    text_tokenized: str
    intent: str | None = None
    standalone_question: str | None = None
    sql: list[dict[str, Any]] | None = None
    tables: list[str] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)
    row_count: int = 0
    truncated: bool = False
    latency_ms: int = 0
    step_timings: dict[str, int] = Field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    model_versions: dict[str, str] = Field(default_factory=dict)
    snapshot_version: str | None = None
    interpretation: str | None = None
    rewrites: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    pipeline_trace: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    created_at: datetime | None = None


class ConversationState(BaseModel):
    id: uuid.UUID
    user_id: str
    role: str
    title: str | None = None
    last_result_turn_id: uuid.UUID | None = None
    pending_action: PendingAction | None = None
    carried_filters: CarriedFilters = Field(default_factory=CarriedFilters)
    resolved_entities: dict[str, Any] = Field(default_factory=dict)
    turns: list[Turn] = Field(default_factory=list)
