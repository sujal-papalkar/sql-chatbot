"""
Unified AsyncOpenAI client wrapper:
- Structured outputs (Pydantic)
- Timeouts + 2 retries with exponential backoff on 429/5xx
- Task-based model routing
- Token & USD cost accounting
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Type, TypeVar

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, RateLimitError
from pydantic import BaseModel

from app.llm.budget import current_budget
from app.core.config import settings
from app.core.logger import sanitize_for_log
from app.llm.prompts import PROMPT_VERSION

logger = logging.getLogger("sql_chatbot.llm")
T = TypeVar("T", bound=BaseModel)


def calculate_cost(model_name: str, prompt_tokens: int, completion_tokens: int) -> float | None:
    pricing = settings.model_pricing.get(model_name or "")
    if pricing is None:
        logger.warning("Unknown model '%s' not found in MODEL_PRICING; recording cost as null.", model_name)
        return None
    in_price = float(pricing.get("input", 0.0))
    out_price = float(pricing.get("output", 0.0))
    return (prompt_tokens * in_price + completion_tokens * out_price) / 1_000_000


@dataclass
class LLMCallMeta:
    call_name: str
    model: str
    prompt_version: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float | None
    latency_ms: int


class LLMClient:
    def __init__(self) -> None:
        self._clients_by_loop: dict[int, AsyncOpenAI] = {}

    def _get_client(self) -> AsyncOpenAI:
        loop_id = id(asyncio.get_running_loop())
        client = self._clients_by_loop.get(loop_id)
        if client is None:
            client = AsyncOpenAI(
                api_key=settings.openai_api_key,
                base_url=settings.openai_base_url or None,
                timeout=settings.llm_timeout_seconds,
                max_retries=0,
            )
            self._clients_by_loop[loop_id] = client
        return client

    def model_for_task(self, task: str) -> str:
        mapping = {
            "intent": settings.intent_model,
            "sql": settings.sql_model or settings.openai_model,
            "repair": settings.repair_model or settings.openai_retry_model,
            "planner": settings.planner_model or settings.sql_model,
            "embedding": settings.embedding_model,
        }
        return mapping.get(task, settings.sql_model)

    async def parse_structured(
        self,
        *,
        task: str,
        system_prompt: str,
        user_prompt: str,
        response_model: Type[T],
        temperature: float = 0.0,
        max_tokens: int = 1200,
    ) -> tuple[T, LLMCallMeta]:
        model = self.model_for_task(task)
        if response_model.__name__ == "SQLIntentReview" and settings.review_model:
            model = settings.review_model
        last_exc: Exception | None = None
        t0 = time.perf_counter()
        if settings.app_env.lower() == "dev":
            logger.info(
                "[STAGE:llm_context] task=%s model=%s system_prompt=%s user_prompt=%s",
                task,
                model,
                sanitize_for_log(system_prompt, max_len=1500),
                sanitize_for_log(user_prompt, max_len=2500),
            )

        request_options = (
            {"max_completion_tokens": max_tokens + settings.llm_reasoning_headroom_tokens}
            if model.startswith("gpt-6")
            else {"temperature": temperature, "max_tokens": max_tokens}
        )
        effort = (
            settings.review_reasoning_effort if response_model.__name__ == "SQLIntentReview"
            else getattr(settings, f"{task}_reasoning_effort", "")
        )
        if effort and model.startswith("gpt-6"):
            request_options["reasoning_effort"] = effort
        budget = current_budget.get()
        for attempt in range(3):
            if budget:
                budget.reserve()
            try:
                resp = await self._get_client().beta.chat.completions.parse(
                    model=model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    response_format=response_model,
                    **request_options,
                )
                usage = resp.usage
                pt = int(usage.prompt_tokens) if usage else 0
                ct = int(usage.completion_tokens) if usage else 0
                tt = int(usage.total_tokens) if usage else (pt + ct)
                if budget:
                    budget.tokens += tt
                parsed = resp.choices[0].message.parsed
                if parsed is None:
                    raise ValueError(f"LLM returned empty parsed output for {task}")
                meta = LLMCallMeta(
                    call_name=task,
                    model=model,
                    prompt_version=PROMPT_VERSION,
                    prompt_tokens=pt,
                    completion_tokens=ct,
                    total_tokens=tt,
                    cost_usd=calculate_cost(model, pt, ct),
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                )
                logger.info(
                    "[STAGE:llm_usage] task=%s model=%s prompt_tokens=%d completion_tokens=%d total_tokens=%d cost_usd=%s latency_ms=%d",
                    task, model, pt, ct, tt, meta.cost_usd, meta.latency_ms,
                )
                return parsed, meta
            except (RateLimitError, APITimeoutError, APIConnectionError) as exc:
                last_exc = exc
            except APIStatusError as exc:
                if exc.status_code >= 500 or exc.status_code == 429:
                    last_exc = exc
                else:
                    logger.error(
                        "[STAGE:llm_error] task=%s model=%s status=%s message=%s",
                        task, model, exc.status_code, sanitize_for_log(str(exc.message), max_len=400),
                    )
                    raise
            logger.warning(
                "[STAGE:llm_retry] task=%s model=%s attempt=%d error=%s message=%s",
                task, model, attempt + 1, type(last_exc).__name__, sanitize_for_log(str(last_exc), max_len=300),
            )
            if attempt < 2:
                await asyncio.sleep(0.6 * (2 ** attempt))

        raise RuntimeError(f"LLM call '{task}' failed after retries: {last_exc}") from last_exc

    _embed_cache: dict[tuple[str, str], list[float]] = {}

    async def embed_texts(self, texts: list[str]) -> tuple[list[list[float]], int]:
        if not texts:
            return [], 0
        model = self.model_for_task("embedding")
        budget = current_budget.get()
        if budget:
            budget.reserve()
        resp = await self._get_client().embeddings.create(model=model, input=texts)
        vectors = [d.embedding for d in sorted(resp.data, key=lambda x: x.index)]
        tokens = int(resp.usage.total_tokens) if resp.usage else 0
        if budget:
            budget.tokens += tokens
        for t, v in zip(texts, vectors):
            if len(self._embed_cache) >= 1024:
                self._embed_cache.clear()
            self._embed_cache[(t, model)] = v
        return vectors, tokens

    async def embed_text_cached(self, text: str) -> list[float]:
        key = (text, self.model_for_task("embedding"))
        cached = self._embed_cache.get(key)
        if cached is not None:
            return cached
        vecs, _ = await self.embed_texts([text])
        return vecs[0]

    async def ping(self) -> bool:
        try:
            await self._get_client().models.list()
            return True
        except Exception:
            return False


llm_client = LLMClient()
