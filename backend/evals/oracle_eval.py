"""
Oracle-Based Component Evaluation Framework.
Isolates failures across 7 configurations on failed golden cases:
1. Existing end-to-end pipeline
2. Oracle Intent & Query Requirements
3. Oracle Tables & Columns
4. Oracle Clinical Value Mappings
5. Oracle Complete Schema + Values + Rules + JOINs (SQL Gen -> Guard -> Execute)
6. Oracle SQL into Guard + Read-Only Execution + Result Verifier
7. Oracle DB Results into Response Generation
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import uuid
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.answer.composer import compose_answer  # noqa: E402
from app.catalog.joins import select_join_context  # noqa: E402
from app.catalog.linking import link_spans  # noqa: E402
from app.catalog.models import RetrievalResult, RetrievedTable  # noqa: E402
from app.catalog.prompt_builder import build_schema_prompt  # noqa: E402
from app.catalog.retrieval import _ensure_cache_loaded, detect_record_scope, retrieve_schema  # noqa: E402
from app.conversation.intent import classify_intent  # noqa: E402
from app.conversation.models import ConversationState  # noqa: E402
from app.core.auth import CurrentUser  # noqa: E402
from app.core.config import settings
from app.core.db import close_pool, run_readonly_query  # noqa: E402
from app.llm.schemas import CarriedFilters, IntentResult  # noqa: E402
from app.pii.guard import PIITokenizer  # noqa: E402
from app import pipeline
from app.pipeline import ChatRequest, run_chat_pipeline  # noqa: E402
from app.sql.executor import guard_repair_execute_verify  # noqa: E402
from app.sql.generator import generate_sql_structured  # noqa: E402
from app.sql.guard import validate_and_rewrite_sql  # noqa: E402
from app.sql.verifier import verify_result  # noqa: E402
from evals.run_evals import _results_match  # noqa: E402
from synthetic_e2e import redacted_sql  # noqa: E402

EVALS_DIR = Path(__file__).resolve().parent


def score_query_batch(results, expected_columns, expected_rows, *, require_nonempty=False):
    if not results:
        return False, "no_executed_queries"
    if any(result.truncated for result in results):
        return False, "truncated_result"
    required = set(expected_columns)
    if any(required - set(result.columns) for result in results):
        return False, "missing_expected_columns"
    if require_nonempty and not expected_rows:
        return False, "empty_reference_cannot_verify_coverage"
    return _results_match([row for result in results for row in result.rows], expected_rows)


def score_runtime_response(response, expected_columns, expected_rows, *, require_nonempty=False):
    if response.status != "ok":
        return False, f"{response.status}:{response.reason_code}"
    results = [
        SimpleNamespace(rows=table["rows"], columns=table["columns"],
                        truncated=bool(table.get("truncated") or response.file_job_id))
        for table in response.tables
    ]
    return score_query_batch(results, expected_columns, expected_rows, require_nonempty=require_nonempty)


async def _eval_case_oracle(case: dict[str, Any], cache: Any, user: CurrentUser, *, full_context_only: bool = False, require_nonempty: bool = False) -> dict[str, Any]:
    q = case["question"]
    exp_sql = case.get("expected_sql") or ""
    out: dict[str, Any] = {"id": case["id"], "configs": {}}

    async def execute_item(item, question, prompt, scope):
        return await guard_repair_execute_verify(
            query_item=item, standalone_question=question, built_prompt=prompt,
            pii=PIITokenizer(), role=user.role, catalog_tables=cache.tables,
            one_to_many_tables=cache.one_to_many_tables, security_tables=cache.security_tables,
            allowed_clinic_ids=user.allowed_clinic_ids, patient_root=cache.patient_root,
            base_to_views=cache.base_to_views, view_sources=cache.view_sources,
            record_scope=scope, catalog_fks=cache.fks,
        )

    # Reference rows from expected_sql
    exp_cols, exp_rows = ([], [])
    if exp_sql:
        try:
            exp_cols, exp_rows = await run_readonly_query(exp_sql, check_explain=False)
        except Exception as exc:
            return {**out, "ref_error": type(exc).__name__}

    reference_ast = sqlglot.parse_one(exp_sql, read="postgres")
    table_aliases = {node.alias_or_name: node.name for node in reference_ast.find_all(exp.Table) if node.name in cache.tables}
    oracle_tables = list(dict.fromkeys(table_aliases.values()))
    protected_columns = set()
    for scope in traverse_scope(reference_ast):
        sources = {alias: node.name for alias, node in scope.sources.items() if isinstance(node, exp.Table)}
        for col in scope.columns:
            candidates = [sources[col.table]] if col.table in sources else list(sources.values()) if not col.table else []
            for name in candidates:
                if name in cache.tables and any(c.column_name == col.name and not c.is_sensitive for c in cache.tables[name].columns):
                    protected_columns.add((name, col.name))
    oracle_values = []
    for predicate in reference_ast.find_all(exp.EQ, exp.ILike, exp.Like):
        lhs, rhs = predicate.this, predicate.expression
        if isinstance(lhs, exp.Column) and isinstance(rhs, exp.Literal) and rhs.is_string:
            operator = "=" if isinstance(predicate, exp.EQ) else predicate.key.upper()
            oracle_values.append(f"{lhs.sql(dialect='postgres')} {operator} {rhs.sql(dialect='postgres')}")

    if not full_context_only:
        # 7. Oracle DB Results -> Response Generation
        try:
            ans, _ = compose_answer(
                standalone_question=q,
                tables_data=[{
                    "title": case.get("category", "Query Result").replace("_", " ").title(),
                    "columns": exp_cols,
                    "rows": exp_rows,
                    "sql": exp_sql,
                }],
                total_rows=len(exp_rows),
                truncated=False,
                exact_count=None,
                auto_corrected_note=None,
                is_large_data=False,
                used_tables=case.get("expected_mandatory_tables") or [],
                catalog_tables=cache.tables,
                fks=cache.fks,
            )
            out["configs"]["7_oracle_response"] = {"pass": bool(ans and ans.strip()) and (
                len(exp_rows) != 1 or len(exp_cols) != 1 or not isinstance(exp_rows[0][exp_cols[0]], int)
                or bool(re.search(rf"(?<!\d){exp_rows[0][exp_cols[0]]}(?!\d)", ans))
            ), "scoring": "nonempty and scalar numeric fidelity when applicable"}
        except Exception as exc:
            out["configs"]["7_oracle_response"] = {"pass": False, "reason": type(exc).__name__}

        # 6. Oracle SQL -> Guard + Execution + Verifier
        try:
            safe_sql = validate_and_rewrite_sql(
                exp_sql,
                role=user.role,
                catalog_tables=cache.tables,
                one_to_many_tables=cache.one_to_many_tables,
                security_tables=cache.security_tables,
                allowed_clinic_ids=user.allowed_clinic_ids,
                patient_root=cache.patient_root,
                base_to_views=cache.base_to_views,
                view_sources=cache.view_sources,
                catalog_fks=cache.fks,
                standalone_question=q,
            )
            g_cols, g_rows = await run_readonly_query(safe_sql)
            vr = verify_result(sql=safe_sql, columns=g_cols, rows=g_rows, catalog_tables=cache.tables)
            matched, reason = _results_match(vr.rows, exp_rows)
            out["configs"]["6_oracle_sql_guard"] = {"pass": matched, "reason": reason}
        except Exception as exc:
            out["configs"]["6_oracle_sql_guard"] = {"pass": False, "reason": type(exc).__name__}

    # 5. Oracle Complete Schema + Values + Rules + JOINs -> SQL Gen -> Guard -> Execute
    try:
        mand = list(case.get("expected_mandatory_tables") or [])
        opt = list(case.get("expected_optional_tables") or [])
        # Prefer unified view if listed in optional/mandatory
        oracle_tbls = list(dict.fromkeys(mand + [t for t in opt if t.startswith("v_")] + (["patient_master"] if "patient_master" in cache.tables and "patient_master" not in mand else [])))
        oracle_tbls = oracle_tables or [t for t in oracle_tbls if t in cache.tables]
        eligible = {n: t for n, t in cache.tables.items() if t.kind != "security"}
        view_names = {n for n, t in cache.tables.items() if t.kind == "view"}
        names, join_inst, join_clauses = select_join_context(
            oracle_tbls, cache.fks, allowed_tables=set(eligible), patient_root=cache.patient_root, view_names=view_names, limit=6,
            required_tables=set(oracle_tbls),
        )
        ret = RetrievalResult(
            tables=[RetrievedTable(table=cache.tables[n], score=1.0, evidence=["oracle"]) for n in names if n in cache.tables],
            join_instructions=join_inst,
            join_sql_clauses=join_clauses,
            confidence=1.0,
        )
        bp = build_schema_prompt(
            case.get("expected_normalized_intent") or q,
            ret,
            base_to_views=cache.base_to_views,
            required_fields=protected_columns, required_tables=set(oracle_tbls), resolved_values=oracle_values,
            grounded_plan={"required_sources": oracle_tbls, "required_output_columns": exp_cols,
                           "verified_relationships": join_inst},
            record_scope=case.get("scope") if case.get("scope") in ("baseline", "visit") else detect_record_scope(q),
        )
        gen_res, gen_meta, _ = await generate_sql_structured(
            standalone_question=case.get("expected_normalized_intent") or q,
            built_prompt=bp,
            carried_filters=CarriedFilters(),
            resolved_block=None,
            snapshot_version=cache.version,
            raw_question=q,
            use_cache=False,
        )
        if full_context_only:
            out["generation"] = {
                "status": gen_res.status,
                "prompt_tables": bp.included_tables,
                "reference_rows": len(exp_rows),
                "reference_columns": exp_cols,
                "sql_shapes": [redacted_sql(item.sql) for item in gen_res.queries],
                "usage": [vars(gen_meta)] if gen_meta else [],
            }
        if gen_res.status == "ok" and gen_res.queries:
            executed = []
            failures = []
            query_results = []
            for index, item in enumerate(gen_res.queries, 1):
                try:
                    er = await execute_item(
                        item, case.get("expected_normalized_intent") or q, bp,
                        case.get("scope") if case.get("scope") in ("baseline", "visit") else None,
                    )
                except Exception as exc:
                    failures.append({"query": index, "reason": type(exc).__name__})
                    continue
                executed.append(er)
                query_results.append({
                    "query": index, "sql": redacted_sql(er.sql), "rows": len(er.rows),
                    "columns": er.columns, "missing_columns": sorted(set(exp_cols) - set(er.columns)),
                    "truncated": er.truncated,
                })
                if full_context_only:
                    out["generation"]["usage"].extend(vars(meta) for meta in [*er.repair_metas, *er.review_metas])
            if full_context_only:
                out["generation"].update({
                    "query_results": query_results, "query_failures": failures,
                    "reference_rows": len(exp_rows), "returned_rows": sum(len(result.rows) for result in executed),
                    "reference_columns": exp_cols, "prompt_tables": bp.included_tables,
                })
            matched, reason = (False, "incomplete_query_execution") if failures else score_query_batch(
                executed, exp_cols, exp_rows, require_nonempty=require_nonempty,
            )
            out["configs"]["5_oracle_full_context"] = {
                "pass": matched, "reason": reason, "sql": [query["sql"] for query in query_results],
            }
        else:
            out["configs"]["5_oracle_full_context"] = {"pass": False, "reason": f"gen_{gen_res.status}"}
    except Exception as exc:
        out["configs"]["5_oracle_full_context"] = {"pass": False, "reason": type(exc).__name__}

    if full_context_only:
        return out

    # 1. Existing End-to-End Pipeline (with current settings)
    try:
        r1 = await run_chat_pipeline(req=ChatRequest(message=q), user=user)
        matched, reason = score_runtime_response(r1, exp_cols, exp_rows, require_nonempty=require_nonempty)
        out["configs"]["1_e2e_pipeline"] = {
            "pass": matched, "reason": reason, "sql": [redacted_sql(t.get("sql", "")) for t in r1.tables],
        }
    except Exception as exc:
        out["configs"]["1_e2e_pipeline"] = {"pass": False, "reason": type(exc).__name__}

    # 2. Oracle Intent / Normalized Question -> Pipeline from retrieval onwards
    try:
        norm_q = case.get("expected_normalized_intent") or q
        async def inject_intent(**kwargs):
            return IntentResult(intent="data_query", standalone_question=norm_q, normalized_question=norm_q), None, None, None

        original_classifier = pipeline.classify_intent
        pipeline.classify_intent = inject_intent
        try:
            r2 = await run_chat_pipeline(req=ChatRequest(message=q), user=user)
        finally:
            pipeline.classify_intent = original_classifier
        matched, reason = score_runtime_response(r2, exp_cols, exp_rows, require_nonempty=require_nonempty)
        out["configs"]["2_oracle_intent"] = {"pass": matched, "reason": reason}
    except Exception as exc:
        out["configs"]["2_oracle_intent"] = {"pass": False, "reason": type(exc).__name__}

    # 3. Oracle Tables & Columns (real intent + real value linking + oracle tables -> SQL Gen -> Guard -> Execute)
    try:
        intent_res, _, _, _ = await classify_intent(
            safe_message=q, state=ConversationState(id=uuid.uuid4(), user_id="oracle", role="doctor"), raw_token_values={}, catalog_version=cache.version,
        )
        link_out = await link_spans(spans=intent_res.spans, unknown_or_near_tokens=[], catalog_version=cache.version)
        resolved_lines = [
            f"- {r.raw} -> {r.target_table}.{r.target_column} = {r.resolved_value!r}"
            for r in link_out.resolved_values
        ]
        mand = list(case.get("expected_mandatory_tables") or [])
        opt = list(case.get("expected_optional_tables") or [])
        oracle_tbls = [t for t in dict.fromkeys(mand + [t for t in opt if t.startswith("v_")] + (["patient_master"] if "patient_master" in cache.tables else [])) if t in cache.tables]
        oracle_tbls = oracle_tables or oracle_tbls
        eligible = {n: t for n, t in cache.tables.items() if t.kind != "security"}
        view_names = {n for n, t in cache.tables.items() if t.kind == "view"}
        names, join_inst, join_clauses = select_join_context(
            oracle_tbls, cache.fks, allowed_tables=set(eligible), patient_root=cache.patient_root, view_names=view_names, limit=6,
        )
        ret3 = RetrievalResult(
            tables=[RetrievedTable(table=cache.tables[n], score=1.0, evidence=["oracle_tables"]) for n in names if n in cache.tables],
            join_instructions=join_inst, join_sql_clauses=join_clauses, confidence=1.0,
        )
        bp3 = build_schema_prompt(
            intent_res.standalone_question or q, ret3, resolved_values=resolved_lines, required_fields=protected_columns,
            base_to_views=cache.base_to_views, record_scope=detect_record_scope(q),
        )
        gen3, _, _ = await generate_sql_structured(
            standalone_question=intent_res.standalone_question or q, built_prompt=bp3,
            carried_filters=CarriedFilters(), resolved_block="\n".join(resolved_lines) or None,
            snapshot_version=cache.version, raw_question=q, use_cache=False,
        )
        if gen3.status == "ok" and gen3.queries:
            results = []
            failures = []
            for item in gen3.queries:
                try:
                    results.append(await execute_item(item, intent_res.standalone_question or q, bp3, detect_record_scope(q)))
                except Exception as exc:
                    failures.append(type(exc).__name__)
            matched, reason = (False, "incomplete_query_execution") if failures else score_query_batch(
                results, exp_cols, exp_rows, require_nonempty=require_nonempty,
            )
            out["configs"]["3_oracle_tables"] = {"pass": matched, "reason": reason}
        else:
            out["configs"]["3_oracle_tables"] = {"pass": False, "reason": f"gen_{gen3.status}"}
    except Exception as exc:
        out["configs"]["3_oracle_tables"] = {"pass": False, "reason": type(exc).__name__}

    # 4. Oracle Clinical Value Mappings (real intent + real retrieval + oracle WHERE value literals -> SQL Gen -> Guard -> Execute)
    try:
        effective_q4 = intent_res.standalone_question or q if "intent_res" in locals() else q
        ret4 = await retrieve_schema(effective_q4, carried_filters=CarriedFilters(), raw_question=q)
        oracle_val_lines = oracle_values
        bp4 = build_schema_prompt(
            effective_q4, ret4, resolved_values=oracle_val_lines,
            base_to_views=cache.base_to_views, record_scope=detect_record_scope(q),
        )
        gen4, _, _ = await generate_sql_structured(
            standalone_question=effective_q4, built_prompt=bp4,
            carried_filters=CarriedFilters(), resolved_block="\n".join(oracle_val_lines) or None,
            snapshot_version=cache.version, raw_question=q, use_cache=False,
        )
        if gen4.status == "ok" and gen4.queries:
            results = []
            failures = []
            for item in gen4.queries:
                try:
                    results.append(await execute_item(item, effective_q4, bp4, detect_record_scope(q)))
                except Exception as exc:
                    failures.append(type(exc).__name__)
            matched, reason = (False, "incomplete_query_execution") if failures else score_query_batch(
                results, exp_cols, exp_rows, require_nonempty=require_nonempty,
            )
            out["configs"]["4_oracle_values"] = {"pass": matched, "reason": reason}
        else:
            out["configs"]["4_oracle_values"] = {"pass": False, "reason": f"gen_{gen4.status}"}
    except Exception as exc:
        out["configs"]["4_oracle_values"] = {"pass": False, "reason": type(exc).__name__}

    return out


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=str, default=str(EVALS_DIR / "results" / "20261202_092935.json"))
    parser.add_argument("--golden", type=str, default=str(EVALS_DIR / "golden_v3.yaml"))
    parser.add_argument("--limit", type=int, default=12)
    parser.add_argument("--database", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    if not re.fullmatch(r"rasayu_nlq_eval_[a-f0-9]{8}", args.database):
        raise SystemExit("An isolated synthetic database is required.")
    settings.db_name = args.database
    logging.disable(logging.CRITICAL)
    pipeline.configure_logging = lambda: None
    rep = json.loads(Path(args.report).read_text(encoding="utf-8"))
    failed_ids = [c["id"] for c in rep.get("golden", rep.get("cases", [])) if c.get("status") != "PASS"][: args.limit]
    cases = {c["id"]: c for c in yaml.safe_load(Path(args.golden).read_text(encoding="utf-8"))}

    cache = await _ensure_cache_loaded()
    user = CurrentUser(user_id=f"oracle-{uuid.uuid4().hex}", role="doctor", name="Oracle", allowed_clinic_ids=[])

    results = []
    for cid in failed_ids:
        if cid in cases and cases[cid].get("expected_sql"):
            res = await _eval_case_oracle(cases[cid], cache, user)
            results.append(res)
            args.output.write_text(json.dumps({"database": args.database, "cases": results}, indent=2), encoding="utf-8")
            summary_str = " | ".join(f"{k}={'PASS' if v.get('pass') else 'FAIL'}" for k, v in sorted(res["configs"].items()))
            print(f"[{cid}] {summary_str}")

    totals: dict[str, list[bool]] = {}
    for res in results:
        for k, v in res["configs"].items():
            totals.setdefault(k, []).append(bool(v.get("pass")))
    print("\n=== ORACLE COMPONENT ISOLATION SUMMARY ===")
    for k in sorted(totals):
        vals = totals[k]
        print(f"  {k:25s}: {sum(vals)}/{len(vals)} ({sum(vals)/max(1,len(vals))*100:.1f}%)")

    await close_pool()
    print(f"Saved oracle report to {args.output}")


if __name__ == "__main__":
    asyncio.run(main())
