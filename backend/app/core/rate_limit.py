import time
from collections import defaultdict
from typing import Protocol

from fastapi import HTTPException, status

from app.core.config import settings


class RateLimiter(Protocol):
    def check(self, key: str) -> None:
        ...


class InMemorySlidingWindowRateLimiter:
    """Sliding-window in-memory rate limiter behind a clean swappable interface."""

    def __init__(self, limit_per_minute: int | None = None, window_seconds: float = 60.0):
        self._limit = limit_per_minute
        self._window = window_seconds
        self._buckets: dict[str, list[float]] = defaultdict(list)

    def check(self, key: str) -> None:
        limit = self._limit if self._limit is not None else settings.rate_limit_per_minute
        now = time.monotonic()
        bucket = [t for t in self._buckets[key] if now - t < self._window]
        if len(bucket) >= limit:
            self._buckets[key] = bucket
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Please wait a minute before trying again.",
            )
        bucket.append(now)
        self._buckets[key] = bucket

    def reset(self) -> None:
        self._buckets.clear()


rate_limiter = InMemorySlidingWindowRateLimiter()
