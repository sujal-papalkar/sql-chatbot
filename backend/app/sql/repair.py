"""
SQL Repair (LLM call #4): repairs failed SQL using the exact guard/DB error and SAME schema context.
Max 2 attempts.
"""
from __future__ import annotations

import logging

from app.catalog.models import BuiltPrompt
from app.llm.client import LLMCallMeta, llm_client
from app.llm.prompts import REPAIR_SYSTEM_PROMPT
from app.llm.schemas import SQLRepairResult

logger = logging.getLogger("sql_chatbot.sql.repair")


async def repair_sql(
    *,
    standalone_question: str,
    failed_sql: str,
    error_message: str,
    built_prompt: BuiltPrompt,
) -> tuple[SQLRepairResult, LLMCallMeta]:
    error_class = type(error_message).__name__ if not isinstance(error_message, str) else error_message.split(":")[0][:60]
    logger.warning("Triggering SQL repair (error_class=%s): %s", error_class, str(error_message)[:200])

    user_prompt = (
        f"SCHEMA CONTEXT:\n{built_prompt.schema_text}\n\n"
        f"QUESTION: {standalone_question}\n"
        f"FAILED SQL:\n{failed_sql}\n\n"
        f"ERROR:\n{error_message}"
    )
    return await llm_client.parse_structured(
        task="repair",
        system_prompt=REPAIR_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        response_model=SQLRepairResult,
        temperature=0.0,
        max_tokens=800,
    )
