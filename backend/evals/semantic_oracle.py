"""Run corrected full-context scoring against a nonempty isolated fixture."""
import argparse
import asyncio
import json
import logging
from pathlib import Path
import time
from uuid import uuid4

import oracle_eval as oracle

from app.llm.budget import ProviderBudget, provider_budget
from app.core.db import get_pool
from synthetic_e2e import STAGE_CAPTURE, inspect_turn
from app.core.logger import set_request_id

DATABASE = "rasayu_nlq_eval_44c9f79f"
TARGETS = {"base_08", "base_21", "base_22"}


async def seed_clinic_records():
    # These source names come from verified PostgreSQL view lineage and the oracle.
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        if await conn.fetchval("SELECT current_database()") != DATABASE:
            raise RuntimeError("Fixture writes require the dedicated synthetic database.")
        records = []
        for index, (clinic, schema, chemo_source) in enumerate((
            ("DWC", "dwc", "dwc_baseline_chemo_radiation"),
            ("RAC", "rac", "rac_baseline_chemotherapy_radiation"),
        )):
            patient = await conn.fetchrow(
                """
                SELECT p.id, c.hospital_id, p.clinic_id
                FROM public.patient_master p JOIN public.clinic_master c ON c.id = p.clinic_id
                WHERE p.is_active AND upper(c.clinic_name) = $1
                ORDER BY p.id LIMIT 1
                """, clinic,
            )
            if patient is None:
                raise RuntimeError("The synthetic fixture lacks an active patient for a requested clinic.")
            await conn.execute(
                """
                INSERT INTO public.hospital_master (id, hospital_name, is_active)
                VALUES ($1, 'Synthetic evaluation hospital', TRUE) ON CONFLICT (id) DO NOTHING
                """, patient["hospital_id"],
            )
            for offset, source in enumerate((f"{schema}_baseline_surgical_history", chemo_source)):
                fixture_id = -620010 - 2 * index - offset
                date_column = ", start_date" if offset else ", surgery_year"
                date_value = ", DATE '2024-01-15'" if offset else ", 2024"
                await conn.execute(
                    f"""
                    INSERT INTO {schema}.{source} (id, hospital_id, clinic_id, patient_id, is_active{date_column})
                    VALUES ($1, $2, $3, $4, TRUE{date_value})
                    ON CONFLICT (id) DO NOTHING
                    """,
                    fixture_id, patient["hospital_id"], patient["clinic_id"], patient["id"],
                )
                assert await conn.fetchval(
                    f"SELECT EXISTS (SELECT 1 FROM {schema}.{source} WHERE id=$1 AND clinic_id=$2 AND is_active)",
                    fixture_id, patient["clinic_id"],
                )
                await conn.execute(
                    f"UPDATE chatbot.catalog_tables SET row_count=(SELECT COUNT(*) FROM {schema}.{source}) WHERE table_name=$1",
                    source,
                )
            records.append(patient["clinic_id"])
        summary = await conn.fetch(
            """
            SELECT clinic_id, COUNT(*) AS rows FROM public.v_chemo_radiation_all
            WHERE stage = 'baseline' AND clinic_id = ANY($1::int[]) GROUP BY clinic_id
            """, records,
        )
        assert {row["clinic_id"] for row in summary} == set(records)
        await conn.execute(
            "UPDATE chatbot.catalog_tables SET row_count=(SELECT COUNT(*) FROM public.v_chemo_radiation_all) "
            "WHERE table_name='v_chemo_radiation_all'"
        )
        return sorted(records)


async def main(args):
    oracle.settings.db_name = DATABASE
    oracle.settings.sql_model = "gpt-6.2-sol"
    root = logging.getLogger()
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    root.addHandler(STAGE_CAPTURE)
    root.setLevel(logging.INFO)
    oracle.pipeline.configure_logging = lambda: None
    cases = {case["id"]: case for case in oracle.yaml.safe_load((oracle.EVALS_DIR / "golden_v3.yaml").read_text(encoding="utf-8"))}
    prior = json.loads((oracle.EVALS_DIR / "results/oracle_root_causes_final.json").read_text(encoding="utf-8"))
    all_ids = [row["id"] for row in prior["cases"]]

    async def batch(ids, label, runtime=False):
        started = time.perf_counter()
        report = {"database": DATABASE, "model": oracle.settings.sql_model, "batch": label,
                  "cases": [], "expected_ids": ids}
        path = args.output / f"semantic_oracle_{args.label_prefix}{label}.json"

        def save():
            report["wall_s"] = round(time.perf_counter() - started, 2)
            path.write_text(json.dumps(report, indent=2), encoding="utf-8")

        async def measure(cid):
            async with gate:
                begin = time.perf_counter()
                usage = ProviderBudget(20, 100000)
                prefix = "semantic-recheck" if args.runtime_case else "semantic"
                user = oracle.CurrentUser(
                    user_id=f"{prefix}-{uuid4().hex}", role="doctor", name="Oracle", allowed_clinic_ids=clinics,
                )
                with provider_budget(usage):
                    if runtime:
                        case = cases[cid]
                        expected_cols, expected = await oracle.run_readonly_query(case["expected_sql"], check_explain=False)
                        request_id = set_request_id(uuid4().hex)
                        response = await oracle.run_chat_pipeline(req=oracle.ChatRequest(message=case["question"]), user=user)
                        matched, reason = oracle.score_runtime_response(
                            response, expected_cols, expected, require_nonempty=True,
                        )
                        trace, _ = await inspect_turn(await get_pool(), str(response.turn_id))
                        prompt_tables = trace.get("prompt_context", {}).get("tables", [])
                        reference_sources = sorted({
                            node.name for node in oracle.sqlglot.parse_one(case["expected_sql"], read="postgres").find_all(oracle.exp.Table)
                            if node.name in cache.tables
                        })
                        reference_fields = set()
                        required_relationships = set()
                        for scope in oracle.traverse_scope(oracle.sqlglot.parse_one(case["expected_sql"], read="postgres")):
                            sources = {alias: table.name for alias, table in scope.sources.items() if isinstance(table, oracle.exp.Table)}
                            for join in scope.expression.args.get("joins") or ():
                                predicate = join.args.get("on")
                                if predicate is None:
                                    continue
                                for equality in predicate.find_all(oracle.exp.EQ):
                                    left, right = equality.left, equality.right
                                    if not isinstance(left, oracle.exp.Column) or not isinstance(right, oracle.exp.Column):
                                        continue
                                    for src, dst in ((left, right), (right, left)):
                                        for fk in cache.fks:
                                            if (fk.src_table, fk.src_column, fk.dst_table, fk.dst_column) == (
                                                sources.get(src.table), src.name, sources.get(dst.table), dst.name,
                                            ):
                                                required_relationships.add((fk.src_table, fk.src_column, fk.dst_table, fk.dst_column))
                            for field in scope.columns:
                                candidates = [sources[field.table]] if field.table in sources else list(sources.values()) if not field.table else []
                                eligible = [name for name in candidates if name in cache.tables
                                            and any(column.column_name == field.name and not column.is_sensitive
                                                    for column in cache.tables[name].columns)]
                                if len(eligible) == 1:
                                    reference_fields.add((eligible[0], field.name))
                        visible_columns = trace.get("prompt_context", {}).get("columns", {})
                        prompt_meta = trace.get("prompt_context", {})
                        serialized_relationships = set()
                        for description in prompt_meta.get("relationships", []):
                            endpoints = oracle.re.findall(r"`([^`]+)`\.(\w+)", description)
                            if len(endpoints) == 2:
                                serialized_relationships.add((*endpoints[0], *endpoints[1]))
                                serialized_relationships.add((*endpoints[1], *endpoints[0]))
                        rule_tables = {name for name in reference_sources
                                       if cache.tables[name].reviewed and cache.tables[name].business_rules}
                        missing_inputs = sorted(
                            (table, column) for table, column in reference_fields
                            if column not in visible_columns.get(table, [])
                        ) if visible_columns else None

                        async def clinic_counts(rows):
                            ids = [row.get("patient_id") for row in rows]
                            if not ids or not all(isinstance(value, int) for value in ids):
                                return None
                            _, counts = await oracle.run_readonly_query(
                                "SELECT p.clinic_id, count(*) AS count FROM unnest($1::int[]) ids(id) "
                                "JOIN public.patient_master p ON p.id = ids.id GROUP BY p.clinic_id",
                                parameters=(ids,), check_explain=False,
                            )
                            return {str(row["clinic_id"]): row["count"] for row in counts}

                        result = {"id": cid, "pass": matched and response.status == "ok", "reason": reason,
                                  "reference_fields_missing_from_prompt": missing_inputs,
                                  "reference_relationships_missing_from_prompt": sorted(required_relationships - serialized_relationships)
                                  if "relationships" in prompt_meta else None,
                                  "reviewed_reference_rules_missing_from_prompt": sorted(rule_tables - set(prompt_meta.get("reviewed_rule_tables", [])))
                                  if "reviewed_rule_tables" in prompt_meta else None,
                                  "reference_rows_by_clinic": await clinic_counts(expected),
                                  "returned_rows_by_clinic": await clinic_counts(
                                      [row for table in response.tables for row in table["rows"]],
                                  ),
                                  "reference_sources": reference_sources,
                                  "reference_sources_missing_from_prompt": sorted(set(reference_sources) - set(prompt_tables)),
                                  "required_columns": expected_cols,
                                  "missing_columns_by_result": [sorted(set(expected_cols) - set(t["columns"])) for t in response.tables],
                                  "trace": trace,
                                  "stage_events": STAGE_CAPTURE.by_request.pop(request_id, []),
                                  "response_status": response.status, "reason_code": response.reason_code,
                                  "sql": [oracle.redacted_sql(t.get("sql")) for t in response.tables],
                                  "rows": sum(len(table["rows"]) for table in response.tables), "reference_rows": len(expected)}
                    else:
                        result = await oracle._eval_case_oracle(
                            cases[cid], cache, user, full_context_only=True, require_nonempty=True,
                        )
                result["elapsed_s"] = round(time.perf_counter() - begin, 2)
                if runtime:
                    result["recorded_model_calls"] = len(result["trace"].get("llm_usage", []))
                    result["recorded_model_tokens"] = result["trace"].get("tokens", 0)
                else:
                    result["provider_calls"] = usage.calls
                    result["provider_tokens"] = usage.tokens
                report["cases"].append(result)
                save()
                record = result if runtime else result.get("configs", {}).get("5_oracle_full_context", result)
                print(label, cid, record.get("pass"), record.get("reason", result.get("ref_error")), flush=True)

        gate = asyncio.Semaphore(args.parallel)
        try:
            async with asyncio.timeout(295):
                await asyncio.gather(*(measure(cid) for cid in ids))
        except TimeoutError:
            report["stop_reason"] = "batch_deadline"
        finally:
            save()
        return len(report["cases"]) == len(ids) and all(
            row.get("configs", {}).get("5_oracle_full_context", {}).get("pass") for row in report["cases"]
        )

    try:
        clinics = await seed_clinic_records()
        if args.populate_empty:
            from projection_fixtures import seed_projection_fixtures
            await seed_projection_fixtures(DATABASE, cases, args.output / "projection_fixture_validation.json")
        cache = await oracle._ensure_cache_loaded()
        if args.runtime_batch:
            requested = args.runtime_batch.split(",") if args.runtime_batch != "all" else all_ids
            if not set(requested) <= set(all_ids) or len(set(requested)) != len(requested):
                raise ValueError("Select unique existing oracle case IDs.")
            label = "full_context_batch" if args.full_context else "runtime_batch" if args.runtime_batch == "all" else "runtime_targeted"
            await batch(requested, label, runtime=not args.full_context)
            return
        if args.runtime_case:
            if args.runtime_case not in all_ids:
                raise ValueError("Runtime verification requires an existing oracle case.")
            previous = json.loads((args.output / "semantic_oracle_three.json").read_text(encoding="utf-8"))
            if {row["id"] for row in previous["cases"] if row["configs"]["5_oracle_full_context"]["pass"]} != TARGETS:
                raise ValueError("The corrected three-case oracle gate has not passed.")
            await batch([args.runtime_case], f"runtime_{args.runtime_case}", runtime=True)
            return
        passed = await batch([cid for cid in all_ids if cid in TARGETS], "three")
        if passed and not args.three_only:
            await batch(all_ids, "twelve")
            await batch(all_ids, "runtime", runtime=True)
    finally:
        await oracle.close_pool()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=oracle.EVALS_DIR / "results")
    parser.add_argument("--label-prefix", choices=("", "initial_", "baseline_", "projection_", "final_", "verified_", "output_"), default="")
    parser.add_argument("--runtime-batch", help="Comma-separated oracle IDs or all")
    parser.add_argument("--runtime-case")
    parser.add_argument("--populate-empty", action="store_true")
    parser.add_argument("--full-context", action="store_true")
    parser.add_argument("--three-only", action="store_true")
    parser.add_argument("--parallel", type=int, choices=(1, 2, 3), default=2)
    asyncio.run(main(parser.parse_args()))
