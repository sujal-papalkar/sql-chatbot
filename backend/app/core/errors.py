"""Typed pipeline errors for clean error boundaries (B4)."""
from __future__ import annotations



class PipelineError(Exception):
    reason_code: str = "pipeline_error"
    user_message: str = "I could not answer that question."

    def __init__(self, detail: str = "", user_message: str | None = None):
        super().__init__(detail or self.user_message)
        self.detail = detail
        if user_message:
            self.user_message = user_message


class GuardRejected(PipelineError):
    reason_code = "guard_rejected"
    user_message = "The generated query did not pass security or schema checks."


class RepairExhausted(PipelineError):
    reason_code = "repair_exhausted"
    user_message = "I could not construct a valid database query for that question."


class ExecutionFailed(PipelineError):
    reason_code = "execution_failed"
    user_message = "Database query execution failed."


class QueryTimeout(PipelineError):
    reason_code = "query_timeout"
    user_message = "The query took too long to execute. Try narrowing your filters."


class LLMUnavailable(PipelineError):
    reason_code = "llm_unavailable"
    user_message = "The language model service is temporarily unavailable."


class RetrievalEmpty(PipelineError):
    reason_code = "retrieval_empty"
    user_message = "Could you clarify which clinical area or table you want to query?"


class BudgetExhausted(PipelineError):
    reason_code = "budget_exhausted"
    user_message = "I reached the processing limit for this question. Try narrowing its scope."
