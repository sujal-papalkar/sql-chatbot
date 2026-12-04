"""Ground query requirements in the catalog before constructing SQL context."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import get_args

from app.catalog.models import CatalogTable, RetrievalResult, RetrievedTable
from app.llm.schemas import QuerySection

_STOPWORDS = {"a", "the", "of", "and", "or", "in", "on", "for", "by", "to", "with", "records", "details", "information", "number", "numbers",
              "per", "each", "every", "how", "many", "count", "counts", "list", "show", "which"}
_FIELD_SYNONYMS = {
    "contact": frozenset({"contact", "phone", "mobile", "email"}),
    "phone": frozenset({"phone", "mobile", "contact"}),
    "medication": frozenset({"medication", "medicine", "drug", "generic", "brand"}),
    "diagnosis": frozenset({"diagnosis", "disease", "nidan"}),
}


# Everyday words and the spelling the schema uses for the same thing.
_ROLE_SYNONYMS = {
    "doctor": "physician", "consultant": "physician", "vaidya": "physician",
}

# Record stages a section can be limited to, as the intent schema defines them.
_RECORD_SCOPES = frozenset(
    value for arg in get_args(QuerySection.model_fields["record_scope"].annotation) for value in get_args(arg)
)


def _singular(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") else word


@lru_cache(maxsize=8192)
def _terms(text: str) -> frozenset[str]:
    return frozenset(
        _ROLE_SYNONYMS.get(word, _ROLE_SYNONYMS.get(_singular(word), _singular(word)))
        for word in re.findall(r"[a-z0-9]+", text.casefold())
        if word not in _STOPWORDS and not word.isdigit()
    )


# Words that describe the shape of a record section rather than which section it is.
_GENERIC_SECTION_TERMS = frozenset({"history", "method", "type", "detail", "record", "use", "list", "name", "value"})


def _same_term(a: str, b: str) -> bool:
    """Match plural/derived spellings such as diagnoses/diagnosis or chemo/chemotherapy."""
    if a == b:
        return True
    shared = 0
    for left, right in zip(a, b):
        if left != right:
            break
        shared += 1
    return shared >= 5 and shared >= min(len(a), len(b)) - 1


def _field_column(table: CatalogTable, words: frozenset[str]) -> str | None:
    """Return the best non-sensitive column of `table` that names the requested field."""
    candidates = []
    for column in table.columns:
        if column.is_sensitive:
            continue
        name_terms = _terms(column.column_name)
        if words <= name_terms:
            strength = 3
        elif all(({word} | _FIELD_SYNONYMS.get(word, set())) & name_terms for word in words):
            strength = 2
        elif column.description and words <= _terms(column.description):
            strength = 1
        else:
            continue
        candidates.append((-strength, len(name_terms - words), column.column_name))
    return min(candidates)[2] if candidates else None


def _section_sources(
    words: frozenset[str],
    eligible: dict[str, CatalogTable],
    record_scope: str | None,
    scores: dict[str, float],
) -> list[str]:
    """Record sources whose own name is the requested field, e.g. "diet habits" -> dwc_diet_habit.

    Baseline sections are separate tables, so a requested section is covered by a table
    rather than by a column of the patient source. Unified views are preferred because they
    already combine the clinic-specific tables.
    """
    specific = words - _GENERIC_SECTION_TERMS or words
    found = []
    for name, table in eligible.items():
        if table.kind not in {"table", "view"}:
            continue
        labels = _terms(name)
        if record_scope and (_RECORD_SCOPES & labels) - {record_scope}:
            continue
        if all(any(_same_term(term, label) for label in labels) for term in specific):
            found.append(name)
    views = [name for name in found if eligible[name].kind == "view"]
    return sorted(views or found, key=lambda name: (-scores.get(name, 0.0), name))[:4]


def _overlap(words: frozenset[str], labels: frozenset[str] | set[str]) -> set[str]:
    """Requested words that match a label, allowing plural, derived and role spellings."""
    return {
        word for word in words
        if any(_same_term(word, label) or _ROLE_SYNONYMS.get(word) == label for label in labels)
    }


def _value_terms(item: RetrievedTable | None) -> frozenset[str]:
    """Words of stored values that retrieval matched directly on this source."""
    if item is None:
        return frozenset()
    return frozenset().union(*(
        _terms(evidence.partition(":")[2]) for evidence in item.evidence if evidence.startswith("value:")
    ))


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
    *,
    clinic: str | None = None,
) -> tuple[RetrievalResult, Coverage]:
    """``clinic`` is the clinic the user named; a single-clinic section prefers that clinic's source."""
    candidates = {item.table.table_name: item for item in retrieved.tables}
    pins: set[tuple[str, str]] = set()
    chosen: list[str] = []
    missing: list[str] = []
    combined_sources: list[frozenset[str]] = []
    # Words naming the patient population ("patients with ...") say who is counted, not
    # which source holds the section, so a source need not repeat them.
    population = frozenset().union(*(_terms(name) for name, table in eligible.items() if table.kind == "patient_root"))
    # Twin sources hold one section, so each is also named by its twins' words, without
    # their clinic ("medicines" in rac names the dwc "current_medication" section too).
    twin_labels: dict[str, frozenset[str]] = {}
    for name, table in eligible.items():
        if table.twin_group:
            twin_labels[table.twin_group] = twin_labels.get(table.twin_group, frozenset()) | (
                _terms(name) - {table.schema_name.casefold()}
            )
    for section in sections:
        entity = _terms(section.entity)
        if not entity:
            continue
        subject = entity - population or entity
        # The topic words: what the section is about, apart from who and which record stage.
        topic = subject - _RECORD_SCOPES or subject
        fields = {field: _terms(field) for field in section.requested_fields if _terms(field)}
        matches = []
        coverage_by_table: dict[str, dict[str, set[str]]] = {}
        for table_name, table in eligible.items():
            if table.kind == "security":
                continue
            labels = _terms(table_name) | twin_labels.get(table.twin_group or "", frozenset())
            description = _terms(f"{table.domain} {table.description}")
            # A source is named by its own labels and by the stored values matched on it.
            named = _overlap(entity, labels | _value_terms(candidates.get(table_name)))
            entity_overlap = named | _overlap(entity, description)
            if not entity_overlap:
                continue
            if section.record_scope and (
                _RECORD_SCOPES & labels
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
                    if not _overlap(topic, words) or section.record_scope and section.record_scope not in words:
                        continue
                    by_schema.setdefault(metadata.schema_name, set()).add(source)
                if len(by_schema) > 1:
                    coverage_by_table[table_name] = by_schema
            retrieved_score = candidates[table_name].score if table_name in candidates else 0.0
            # The named clinic only breaks ties between sources that name the section.
            named_clinic = int(bool(
                named and section.clinic_scope == "single" and clinic
                and clinic.casefold() in {table.schema_name.casefold(), *labels}
            ))
            matches.append((
                len(hits), int(table_name in coverage_by_table), len(named), named_clinic, len(entity_overlap),
                int(bool(section.record_scope and (
                    section.record_scope in labels or any(c.column_name == "stage" for c in table.columns)
                ))),
                retrieved_score, table_name, hits,
            ))
        if not matches:
            missing.append(section.entity)
            continue
        matches.sort(key=lambda match: match[:-1], reverse=True)
        _, _, _, _, _, _, score, selected, hits = matches[0]
        # Prefer the original retrieval rank over a speculative catalog fallback. The other
        # clinic's twin of a retrieved source holds the same section, so it counts as retrieved.
        twin_group = eligible[selected].twin_group
        if not score and twin_group:
            score = max(
                (item.score for name, item in candidates.items()
                 if name in eligible and eligible[name].twin_group == twin_group),
                default=0.0,
            )
        if not score and not hits and _overlap(subject, _terms(selected) | twin_labels.get(twin_group or "", frozenset())) != subject:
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
        # A requested field that is a record section of its own is covered by that section's
        # source; remaining fields may then be columns of the section source.
        scores = {name: entry.score for name, entry in candidates.items()}
        section_tables: list[str] = []
        unmatched = [field for field in fields if field not in hits]
        for field in list(unmatched):
            sources = _section_sources(fields[field], eligible, section.record_scope, scores)
            if sources:
                section_tables.extend(source for source in sources if source not in section_tables)
                unmatched.remove(field)
        for field in list(unmatched):
            for source in section_tables:
                column = _field_column(eligible[source], fields[field])
                if column:
                    pins.add((source, column))
                    unmatched.remove(field)
                    break
        for source in section_tables:
            chosen.append(source)
            if source not in candidates:
                candidates[source] = RetrievedTable(table=eligible[source], score=0.0, evidence=["requirement_section"])
        missing.extend(unmatched)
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
