"""Prepared, catalog-driven queries for a broad request about one patient's record.

A request such as "medical details" names no particular section, so asking a model to write
several queries is slow and fragile. Instead every in-scope source that holds rows for the
patient is read with a query built from the catalog, and each passes the normal SQL guard.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

from app.catalog.models import CatalogColumn, CatalogFK, CatalogTable
from app.core.db import run_readonly_query
from app.core.errors import GuardRejected
from app.core.logger import get_logger
from app.sql.executor import ExecutedQueryResult
from app.sql.guard import SQLGuardError, SQLSchemaError, validate_and_rewrite_sql

_log = get_logger("sql.patient_overview")

# Words that ask for the whole record rather than a particular section of it.
_BREADTH = {"medical", "clinical", "health", "baseline", "complete", "full", "entire", "overall"}
_SHAPE = {"detail", "details", "record", "records", "information", "info", "data", "profile", "summary", "history", "report"}
_FILLER = {
    "a", "about", "all", "an", "and", "are", "can", "display", "fetch", "for", "get", "give", "her", "his", "i",
    "is", "list", "me", "need", "of", "patient", "patients", "please", "provide", "s", "see", "show", "tell",
    "the", "their", "view", "want", "what", "whole", "you",
}
_BOOKKEEPING = {
    "id", "patient_id", "hospital_id", "clinic_id", "visit_id", "is_active",
    "created_by", "created_on", "updated_by", "updated_on",
}


def is_overview_request(question: str) -> bool:
    """True only when every meaningful word asks for the record as a whole.

    "details of <patient>" qualifies; "diagnosis details of <patient>" does not, because
    "diagnosis" names one section.
    """
    text = re.sub(r"<[A-Z_]+_\d+>", " ", question or "")
    words = set(re.findall(r"[a-z]+", text.casefold())) - _FILLER
    return bool(words) and words <= _BREADTH | _SHAPE


@dataclass(frozen=True)
class PreparedSection:
    title: str
    table: str
    sql: str
    # Cheap test for whether the source holds anything for the patient.
    probe: str


def _title(table: str) -> str:
    words = [word for word in table.split("_") if word not in ("v", "baseline")]
    if words and words[0] in ("dwc", "rac"):
        return f"{' '.join(words[1:]).capitalize()} ({words[0].upper()})"
    return " ".join(words).capitalize()


def _label_column(table: CatalogTable) -> str | None:
    names = [column.column_name for column in table.columns if not column.is_sensitive]
    if "name" in names:
        return "name"
    return next((c.column_name for c in table.columns if c.role == "label" and not c.is_sensitive), None)


def _select_item(
    column: CatalogColumn, fk: CatalogFK | None, catalog: dict[str, CatalogTable], alias: str,
) -> tuple[str | None, str | None]:
    """Return the select expression and any join needed to show `column` readably."""
    name = column.column_name
    if fk is None:
        if name.endswith("_id"):
            return None, None
        return f"t.{name}", None
    target = catalog.get(fk.dst_table.split(".")[-1])
    label = _label_column(target) if target and target.kind in ("lookup", "master") else None
    if label is None:
        return None, None
    output = name[:-3] if name.endswith("_id") else f"{name}_name"
    source = f"{target.schema_name}.{target.table_name}"
    if fk.is_array or column.is_array:
        join = (f"LEFT JOIN LATERAL (SELECT STRING_AGG(DISTINCT {alias}.{label}, ', ') AS {output} "
                f"FROM {source} {alias} WHERE {alias}.{fk.dst_column} = ANY(t.{name})) {alias}_list ON TRUE")
        return f"{alias}_list.{output}", join
    return (f"{alias}.{label} AS {output}",
            f"LEFT JOIN {source} {alias} ON t.{name} = {alias}.{fk.dst_column}")


def build_sections(
    patient_id: int, catalog: dict[str, CatalogTable], fks: list[CatalogFK], scope: set[str] | None,
) -> list[PreparedSection]:
    """One query per in-scope baseline table that records the patient, summary view first."""
    keys = {(fk.src_table.split(".")[-1], fk.src_column): fk for fk in fks}
    sections = []
    names = sorted(name for name in catalog if scope is None or name in scope)
    names.sort(key=lambda name: name != "v_patient_summary")
    for name in names:
        table = catalog[name]
        columns = {column.column_name for column in table.columns}
        if "patient_id" not in columns:
            continue
        if name != "v_patient_summary" and (table.kind != "table" or "baseline" not in name.split("_")):
            continue
        selected, joins = [], []
        for index, column in enumerate(table.columns):
            if column.is_sensitive or column.column_name in _BOOKKEEPING:
                continue
            item, join = _select_item(column, keys.get((name, column.column_name)), catalog, f"l{index}")
            if item:
                selected.append(item)
            if join:
                joins.append(join)
        if not selected:
            continue
        where = f"t.patient_id = {int(patient_id)}" + (" AND t.is_active = TRUE" if "is_active" in columns else "")
        sql = f"SELECT {', '.join(selected)} FROM {table.schema_name}.{name} t {' '.join(joins)} WHERE {where}"
        probe = f"SELECT 1 FROM {table.schema_name}.{name} t WHERE {where}"
        sections.append(PreparedSection(_title(name), name, sql, probe))
    return sections


async def _with_rows(sections: list[PreparedSection]) -> list[PreparedSection]:
    """Skip empty sources before the comparatively slow guard pass; keep all if unsure."""
    if not sections:
        return sections
    sql = " UNION ALL ".join(
        f"SELECT {index} AS section WHERE EXISTS ({section.probe})" for index, section in enumerate(sections)
    )
    try:
        _, rows = await run_readonly_query(sql, check_explain=False)
    except Exception as exc:
        _log.warning("[STAGE:patient_overview] status=probe_failed error=%s", type(exc).__name__)
        return sections
    present = {row["section"] for row in rows}
    return [section for index, section in enumerate(sections) if index in present]


async def run_sections(
    sections: list[PreparedSection], patient_id: int, **guard_options: Any,
) -> tuple[list[ExecutedQueryResult], list[str]]:
    """Guard and run each section; return those with data and the titles that failed."""
    limit = asyncio.Semaphore(6)

    async def run(section: PreparedSection) -> ExecutedQueryResult | str | None:
        """Return the section's data, its title if it failed, or None when it is empty."""
        try:
            safe_sql = validate_and_rewrite_sql(section.sql, required_patient_id=patient_id, **guard_options)
            async with limit:
                columns, rows = await run_readonly_query(safe_sql)
        except SQLSchemaError as exc:
            _log.warning("[STAGE:patient_overview] table=%s status=invalid error=%s", section.table, exc)
            return section.title
        except SQLGuardError as exc:
            raise GuardRejected(str(exc)) from exc
        except Exception as exc:
            _log.warning("[STAGE:patient_overview] table=%s status=failed error=%s", section.table, type(exc).__name__)
            return section.title
        filled = [name for name in columns if any(row.get(name) not in (None, "") for row in rows)]
        if not rows or not filled:
            return None
        return ExecutedQueryResult(
            title=section.title, sql=safe_sql, counts="records", columns=filled,
            rows=[{name: row.get(name) for name in filled} for row in rows],
        )

    outcomes = await asyncio.gather(*(run(section) for section in await _with_rows(sections)))
    results = [item for item in outcomes if isinstance(item, ExecutedQueryResult)]
    failed = [item for item in outcomes if isinstance(item, str)]
    return results, failed


def describe_overview(found: list[ExecutedQueryResult], failed: list[str]) -> tuple[str, str]:
    """Answer text without any patient values, and the response status."""
    if not found:
        if failed:
            return "I could not read this patient's record.", "could_not_answer"
        return "No baseline records were found for this patient.", "ok"
    lines = [f"- {result.title}: {len(result.rows)} record(s)" for result in found]
    answer = "Baseline record, section by section:\n" + "\n".join(lines)
    if failed:
        answer += "\n\nThese sections could not be read:\n" + "\n".join(f"- {title}" for title in failed)
    return answer, "partial" if failed else "ok"
