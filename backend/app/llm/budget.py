"""Request-local model and embedding budget for supervised turns."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from app.core.errors import BudgetExhausted


@dataclass
class ProviderBudget:
    max_calls: int
    max_tokens: int
    calls: int = 0
    tokens: int = 0

    def reserve(self) -> None:
        if self.calls >= self.max_calls or self.tokens >= self.max_tokens:
            raise BudgetExhausted("Provider budget exhausted.")
        self.calls += 1


current_budget: ContextVar[ProviderBudget | None] = ContextVar("nl2sql_provider_budget", default=None)


@contextmanager
def provider_budget(budget: ProviderBudget | None):
    token = current_budget.set(budget)
    try:
        yield
    finally:
        current_budget.reset(token)
