"""
Deterministic, template-based Answer Composer + Catalog-driven Suggestions (NO LLM calls).
"""
from __future__ import annotations

from typing import Any

from app.catalog.models import CatalogFK, CatalogTable


def generate_suggestions_from_catalog(
    *,
    used_tables: list[str],
    catalog_tables: dict[str, CatalogTable],
    fks: list[CatalogFK],
    total_rows: int,
    has_single_count: bool,
) -> list[str]:
    suggestions: list[str] = []
    if has_single_count:
        suggestions.append("Show detailed patient records for this count")

    # Find neighboring tables via FKs and generate suggestions from their stored domains & display names
    used_set = set(used_tables)
    neighbor_tables: list[CatalogTable] = []
    seen_domains: set[str] = set()
    for fk in fks:
        cand_name = None
        if fk.src_table in used_set and fk.dst_table not in used_set:
            cand_name = fk.dst_table
        elif fk.dst_table in used_set and fk.src_table not in used_set:
            cand_name = fk.src_table
        if cand_name:
            ct = catalog_tables.get(cand_name)
            if ct and ct.kind not in ("security", "master", "lookup") and ct.domain not in seen_domains:
                seen_domains.add(ct.domain)
                neighbor_tables.append(ct)

    for ct in neighbor_tables[:2]:
        label = ct.table_name.replace("_", " ")
        if ct.domain and ct.domain != "general":
            suggestions.append(f"Show {ct.domain.replace('_', ' ')} records ({label})")
        else:
            suggestions.append(f"Show {label} records")

    if total_rows > 0 and not has_single_count:
        suggestions.append("Export these results to PDF")

    if not suggestions:
        suggestions = ["Show summary overview", "Export these results to PDF"]
    return suggestions[:3]


def compose_answer(
    *,
    standalone_question: str,
    tables_data: list[dict[str, Any]],
    total_rows: int,
    truncated: bool = False,
    exact_count: int | None = None,
    auto_corrected_note: str | None = None,
    is_large_data: bool = False,
    used_tables: list[str] | None = None,
    catalog_tables: dict[str, CatalogTable] | None = None,
    fks: list[CatalogFK] | None = None,
) -> tuple[str, list[str]]:
    prefix = f"{auto_corrected_note}\n\n" if auto_corrected_note else ""

    if total_rows == 0:
        suggestions = generate_suggestions_from_catalog(
            used_tables=used_tables or [],
            catalog_tables=catalog_tables or {},
            fks=fks or [],
            total_rows=0,
            has_single_count=False,
        )
        return prefix + "No matching records were found for your query.", suggestions

    # Single aggregate count / scalar fast-path (skip if value is NULL)
    if len(tables_data) == 1 and len(tables_data[0].get("rows", [])) == 1 and len(tables_data[0].get("columns", [])) == 1:
        col = tables_data[0]["columns"][0]
        val = tables_data[0]["rows"][0].get(col)
        title = tables_data[0].get("title") or standalone_question
        suggestions = generate_suggestions_from_catalog(
            used_tables=used_tables or [],
            catalog_tables=catalog_tables or {},
            fks=fks or [],
            total_rows=1,
            has_single_count=True,
        )
        if val is None or str(val).strip() == "":
            return f"{prefix}No recorded details were found for {title}.", suggestions
        return f"{prefix}{title}: {val}", suggestions

    if is_large_data:
        if truncated:
            return (
                f"{prefix}The result reached the query limit. Narrow the filters to retrieve the complete result.",
                [],
            )
        msg = (
            f"{prefix}Found {total_rows} records (showing preview). "
            "Would you like me to export the full dataset to PDF?"
        )
        suggestions = ["Yes, export to PDF"]
        return msg, suggestions

    trunc_note = (
        f" (showing first {total_rows} of {exact_count} total records)"
        if truncated and exact_count is not None
        else (" (result capped at max rows)" if truncated else "")
    )
    sections = []
    for t in tables_data:
        rows_list = t.get("rows", [])
        cnt = len(rows_list)
        header = f"{t.get('title', 'Results')}\nReturned {cnt} record{'s' if cnt != 1 else ''}{trunc_note}."
        if 1 <= cnt <= 3:
            detail_lines = []
            for row in rows_list:
                parts = [
                    f"{k.replace('_', ' ')}: {v}"
                    for k, v in row.items()
                    if v is not None and str(v).strip() != "" and k not in ("id", "patient_id")
                ]
                if parts:
                    detail_lines.append("• " + " | ".join(parts))
            if detail_lines:
                header += "\n" + "\n".join(detail_lines)
        sections.append(header)

    suggestions = generate_suggestions_from_catalog(
        used_tables=used_tables or [],
        catalog_tables=catalog_tables or {},
        fks=fks or [],
        total_rows=total_rows,
        has_single_count=False,
    )
    return prefix + "\n\n".join(sections), suggestions
