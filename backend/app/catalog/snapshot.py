"""
Catalog versioning & schema drift detection (zero hardcoded table names).
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field

from app.core.db import get_pool

logger = logging.getLogger("sql_chatbot.catalog.snapshot")


@dataclass
class CatalogSnapshotInfo:
    version: str
    table_count: int
    tables_columns: dict[str, set[str]] = field(default_factory=dict)


def compute_catalog_version(alembic_rev: str, table_sigs: list[str]) -> str:
    h = hashlib.sha256("\n".join(sorted(table_sigs)).encode("utf-8")).hexdigest()[:12]
    return f"{alembic_rev}:{h}"


def diff_snapshots(old: CatalogSnapshotInfo | None, new: CatalogSnapshotInfo) -> dict[str, list[str]]:
    if old is None:
        return {"added_tables": sorted(new.tables_columns.keys()), "removed_tables": [], "changed_tables": []}
    old_names = set(old.tables_columns.keys())
    new_names = set(new.tables_columns.keys())
    added = sorted(new_names - old_names)
    removed = sorted(old_names - new_names)
    changed = sorted(
        t for t in (old_names & new_names)
        if old.tables_columns[t] != new.tables_columns[t]
    )
    return {"added_tables": added, "removed_tables": removed, "changed_tables": changed}


async def get_catalog_version() -> str:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            ver = await conn.fetchval("SELECT value FROM chatbot.catalog_meta WHERE key = 'catalog_version';")
            return str(ver) if ver else "unbuilt"
    except Exception:
        return "unbuilt"
