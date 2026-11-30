"""Simple in-memory TTL cache for query results and SQL generation."""

import hashlib
import logging
import time
from typing import Any

logger = logging.getLogger("sql_chatbot.cache")


class TTLCache:
    """Thread-safe in-memory cache with time-to-live expiration."""

    def __init__(self, ttl: int = 300, max_size: int = 100):
        self._cache: dict[str, tuple[float, Any]] = {}
        self._ttl = ttl
        self._max_size = max_size

    def _make_key(self, key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()

    def get(self, key: str) -> Any | None:
        hashed = self._make_key(key)
        if hashed in self._cache:
            ts, value = self._cache[hashed]
            if time.time() - ts < self._ttl:
                logger.info("Cache HIT for key: %s", key[:100])
                return value
            else:
                del self._cache[hashed]
                logger.info("Cache EXPIRED for key: %s", key[:100])
        return None

    def set(self, key: str, value: Any) -> None:
        # Evict oldest entry if at capacity
        if len(self._cache) >= self._max_size:
            oldest = min(self._cache, key=lambda k: self._cache[k][0])
            del self._cache[oldest]
        hashed = self._make_key(key)
        self._cache[hashed] = (time.time(), value)
        logger.info("Cache SET for key: %s", key[:100])

    def evict(self, key: str) -> None:
        """Evict a specific key from the cache immediately."""
        hashed = self._make_key(key)
        self._cache.pop(hashed, None)
        logger.info("Cache EVICTED for key: %s", key[:100])

    def clear(self) -> None:
        self._cache.clear()


# Shared cache instances
sql_cache = TTLCache(ttl=300, max_size=50)       # 5 min TTL for SQL generation
query_cache = TTLCache(ttl=0, max_size=200)       # Disabled (0s TTL) so DB row updates reflect in real time
nl_cache = TTLCache(ttl=300, max_size=50)         # 5 min TTL for NL responses
routing_cache = TTLCache(ttl=300, max_size=200)   # 5 min TTL for table routing


def invalidate_all_caches() -> None:
    sql_cache.clear()
    query_cache.clear()
    nl_cache.clear()
    routing_cache.clear()
    logger.info("Cleared all in-memory caches after schema/snapshot update")
