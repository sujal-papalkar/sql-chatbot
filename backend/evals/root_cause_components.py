"""Read-only component checks for the logged value, coverage, and contact cases."""
import argparse
import asyncio
import json
import logging
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.catalog.linking import link_spans
from app.catalog.requirements import cover_query_sections, focused_sources
from app.catalog.retrieval import _ensure_cache_loaded, retrieve_schema
from app.core.config import settings
from app.core.db import close_pool, get_pool, run_readonly_query
from app.llm.schemas import QuerySection, SpanItem


async def main(database, output):
    if not re.fullmatch(r"rasayu_nlq_eval_[a-f0-9]{8}", database):
        raise ValueError("An isolated synthetic database is required.")
    settings.db_name = database
    logging.disable(logging.CRITICAL)
    cache = await _ensure_cache_loaded()
    values = []
    inventory_pool = await get_pool()
    for raw, normalized in (
        ("diabetes", "diabetes"), ("sugar", "diabetes"), ("diabtes", "diabetes"),
        ("madhumeh", "diabetes"), ("diabetic nephropathy", "diabetic nephropathy"),
        ("type 2 diabetes mellitus", "type 2 diabetes mellitus"),
    ):
        async with inventory_pool.acquire() as connection, connection.transaction(readonly=True):
            live_exact = await connection.fetchval(
                "SELECT COUNT(*) FROM chatbot.catalog_values WHERE lower(value) = $1", normalized,
            )
        linked = await link_spans(
            spans=[SpanItem(raw=raw, normalized=normalized, kind="entity_value")],
            unknown_or_near_tokens=[], catalog_version=cache.version,
        )
        resolved = [item.resolved_value.casefold() for item in linked.resolved_values]
        values.append({
            "case": raw, "catalog_exact_count": live_exact, "resolved": bool(resolved),
            "source_evidence": linked.schema_evidence_tables,
            "match": resolved == [normalized] if live_exact else not resolved,
        })

    grounding = []
    for question, section, table, columns in (
        ("Patient contact phone number", QuerySection(entity="contact", requested_fields=["phone number"]),
         "patient_contact_master", {"phone_number"}),
        ("Baseline chemo radiation start date", QuerySection(entity="chemo radiation", requested_fields=["start date"], record_scope="baseline"),
         "v_chemo_radiation_all", {"start_date"}),
        ("Baseline surgical history patient ID", QuerySection(entity="surgical history", requested_fields=["patient id"], record_scope="baseline"),
         "dwc_baseline_surgical_history", {"patient_id"}),
    ):
        raw = await retrieve_schema(question)
        _, coverage = cover_query_sections(raw, [section], cache.tables, cache.view_sources)
        pins = set(coverage.field_pins)
        focus = focused_sources([section], coverage, cache.tables)
        compatible = {table, *cache.base_to_views.get(table, ())}
        if "surgical" in table:
            compatible.add("rac_baseline_surgical_history")
        grounding.append({
            "case": question, "expected_sources": sorted(compatible),
            "raw_tables": [item.table.table_name for item in raw.tables],
            "required_sources": coverage.table_pins, "required_fields": sorted(pins),
            "focused_table_count": len(focus) if focus is not None else None,
            "source_match": bool(set(coverage.table_pins) & compatible),
            "column_match": columns <= {column for source, column in pins if source in compatible},
        })

    _, real = await run_readonly_query("""
        SELECT count(*) AS active_contact_rows, count(DISTINCT p.id) AS patients_with_active_contacts
        FROM public.patient_master p JOIN public.patient_contact_master c ON c.patient_id = p.id
        WHERE p.is_active AND c.is_active
    """, check_explain=False)
    _, fixture = await run_readonly_query("""
        WITH patients(id, active) AS (VALUES (1, true), (2, false)),
             contacts(patient_id, phone, active) AS
                 (VALUES (1, 'fixture-a', true), (1, 'fixture-b', true),
                         (1, 'fixture-a', true), (1, 'fixture-c', false), (2, 'fixture-d', true))
        SELECT count(*) AS required_contact_rows,
               count(DISTINCT (p.id, c.phone)) AS deduplicated_phone_rows,
               count(DISTINCT p.id) AS patient_rows
        FROM patients p JOIN contacts c ON p.id = c.patient_id
        WHERE p.active AND c.active
    """, check_explain=False)
    output.write_text(json.dumps({"database": database, "value_linking": values, "grounding": grounding,
                                  "contact_rows": real, "contact_grain_fixture": fixture}, indent=2), encoding="utf-8")
    await close_pool()
    print(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(main(args.database, args.output))
