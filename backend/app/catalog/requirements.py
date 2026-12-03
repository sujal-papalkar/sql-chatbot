"""Ground query requirements in the catalog before constructing SQL context."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache

from app.catalog.models import CatalogTable, RetrievalResult, RetrievedTable
from app.llm.schemas import QuerySection

_STOPWORDS = {"a", "the", "of", "and", "or", "in", "on", "for", "by", "to", "with", "records", "details", "information", "number", "numbers"}
_FIELD_SYNONYMS = {
    "contact": frozenset({"contact", "phone", "mobile", "email"}),
    "phone": frozenset({"phone", "mobile", "contact"}),
    "medication": frozenset({"medication", "medicine", "drug", "generic", "brand"}),
    "diagnosis": frozenset({"diagnosis", "disease", "nidan"}),
}


@lru_cache(maxsize=8192)
def _terms(text: str) -> frozenset[str]:
    return frozenset(
        word[:-1] if len(word) > 4 and word.endswith("s") else word
        for word in re.findall(r"[a-z0-9]+", text.casefold())
        if word not in _STOPWORDS and not word.isdigit()
    )


@dataclass(frozen=True)
class Coverage:
    field_pins: frozenset[tuple[str, str]]
    table_pins: tuple[str, ...]
    missing: tuple[str, ...]
    combined_sources: tuple[frozenset[str], ...] = ()


def cover_query_sections(
    retrieved: RetrievalResult,
    sections: Iterable[QuerySection],
    eligible: dict[str, CatalogTable],
    view_sources: dict[str, set[str]] | None = None,
) -> tuple[RetrievalResult, Coverage]:
    candidates = {item.table.table_name: item for item in retrieved.tables}
    pins: set[tuple[str, str]] = set()
    chosen: list[str] = []
    missing: list[str] = []
    combined_sources: list[frozenset[str]] = []
    for section in sections:
        entity = _terms(section.entity)
        if not entity:
            continue
        fields = {field: _terms(field) for field in section.requested_fields if _terms(field)}
        matches = []
        coverage_by_table: dict[str, dict[str, set[str]]] = {}
        for table_name, table in eligible.items():
            if table.kind == "security":
                continue
            labels = _terms(table_name)
            description = _terms(f"{table.domain} {table.description}")
            entity_overlap = entity & (labels | description)
            if not entity_overlap:
                continue
            if section.record_scope and (
                {"baseline", "visit"} & labels
            ) - {section.record_scope} and section.record_scope not in labels:
                continue
            hits = {}
            for field, words in fields.items():
                candidates_for_field = []
                for column in table.columns:
                    if column.is_sensitive:
                        continue
                    name_terms = _terms(column.column_name)
                    descriptions = _terms(column.description)
                    if words <= name_terms:
                        strength = 3
                    elif all(({word} | _FIELD_SYNONYMS.get(word, set())) & name_terms for word in words):
                        strength = 2
                    elif column.description and words <= descriptions:
                        strength = 1
                    else:
                        continue
                    candidates_for_field.append((-strength, len(name_terms - words), column.column_name))
                if candidates_for_field:
                    hits[field] = min(candidates_for_field)[2]
            if section.clinic_scope != "single" and table.kind == "view":
                by_schema: dict[str, set[str]] = {}
                for source in (view_sources or {}).get(table_name, set()):
                    metadata = eligible.get(source)
                    if metadata is None or metadata.kind != "table" or metadata.schema_name == table.schema_name:
                        continue
                    words = _terms(source)
                    if not entity & words or section.record_scope and section.record_scope not in words:
                        continue
                    by_schema.setdefault(metadata.schema_name, set()).add(source)
                if len(by_schema) > 1:
                    coverage_by_table[table_name] = by_schema
            retrieved_score = candidates[table_name].score if table_name in candidates else 0.0
            matches.append((
                len(hits), int(table_name in coverage_by_table), len(entity & labels), len(entity_overlap),
                int(bool(section.record_scope and section.record_scope in labels)),
                retrieved_score, table_name, hits,
            ))
        if not matches:
            missing.append(section.entity)
            continue
        matches.sort(key=lambda match: match[:-1], reverse=True)
        _, _, _, _, _, score, selected, hits = matches[0]
        # Prefer the original retrieval rank over a speculative catalog fallback.
        if not score and not hits and not entity <= _terms(selected):
            missing.append(section.entity)
            continue
        chosen.append(selected)
        if section.clinic_scope == "combined" and selected in coverage_by_table:
            for sources in coverage_by_table[selected].values():
                combined_sources.append(frozenset({selected, *sources}))
        elif section.clinic_scope == "combined" and eligible[selected].twin_group:
            twin_group = eligible[selected].twin_group
            by_schema: dict[str, list[tuple[str, dict[str, str]]]] = {}
            for *_, name, matched_fields in matches:
                table = eligible[name]
                if table.kind == "table" and table.twin_group == twin_group and set(matched_fields) == set(fields):
                    by_schema.setdefault(table.schema_name, []).append((name, matched_fields))
            if len(by_schema) > 1:
                for alternatives in by_schema.values():
                    name, matched_fields = alternatives[0]
                    chosen.append(name)
                    combined_sources.append(frozenset(candidate for candidate, _ in alternatives))
                    pins.update((name, field) for field in matched_fields.values())
                    if name not in candidates:
                        candidates[name] = RetrievedTable(table=eligible[name], score=0.0, evidence=["required_clinic_source"])
            else:
                missing.append(f"{section.entity} combined-clinic source coverage")
        for field, column in hits.items():
            pins.add((selected, column))
        missing.extend(field for field in fields if field not in hits)
        if selected not in candidates:
            candidates[selected] = RetrievedTable(table=eligible[selected], score=0.0, evidence=["requirement_fallback"])
    return retrieved.model_copy(update={"tables": list(candidates.values())}), Coverage(
        frozenset(pins), tuple(dict.fromkeys(chosen)), tuple(dict.fromkeys(missing)), tuple(combined_sources),
    )


def focused_sources(
    sections: list[QuerySection], coverage: Coverage, eligible: dict[str, CatalogTable],
) -> set[str] | None:
    """Limit optional context when a single explicit source has corroborated field evidence."""
    if len(sections) != 1 or coverage.missing or not coverage.table_pins:
        return None
    if coverage.combined_sources:
        return set(coverage.table_pins).union(*coverage.combined_sources)
    section = sections[0]
    entity = _terms(section.entity)
    if not entity or not all(entity <= _terms(name) for name in coverage.table_pins):
        return None
    if all(eligible[name].kind == "view" for name in coverage.table_pins):
        return set(coverage.table_pins)
    if not coverage.field_pins:
        return None
    return {name for name in eligible if entity <= _terms(name)}
