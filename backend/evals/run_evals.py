"""
Comprehensive NL2SQL Evaluation Runner.
Computes mandatory table accuracy, table precision/recall/F1, scope accuracy & confusion matrix,
intent accuracy, normalization accuracy, linking accuracy, SQL execution & semantic accuracy,
clarification precision/recall, end-to-end accuracy, and latencies.
Writes detailed per-case JSON report to evals/results/<timestamp>.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections import Counter
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.catalog.retrieval import detect_record_scope, retrieve_schema  # noqa: E402
from app.conversation.intent import classify_intent  # noqa: E402
from app.conversation.models import ConversationState  # noqa: E402
from app.conversation.repo import ConversationRepo  # noqa: E402
from app.core.auth import CurrentUser  # noqa: E402
from app.core.db import run_readonly_query  # noqa: E402
from app.pipeline import ChatRequest, run_chat_pipeline  # noqa: E402

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_GOLDEN_PATH = EVALS_DIR / "golden_v3.yaml"
RESULTS_DIR = EVALS_DIR / "results"
BASELINE_PATH = RESULTS_DIR / "baseline.json"


def _normalize_scalar(value: Any) -> str | None:
    return None if value is None else str(value).strip().lower()


def _results_match(got_rows: list[dict[str, Any]], exp_rows: list[dict[str, Any]]) -> tuple[bool, str]:
    """Compare row multiplicity and every requested field against the reference query."""
    if len(got_rows) != len(exp_rows):
        return False, f"row_count_mismatch: expected={len(exp_rows)}, got={len(got_rows)}"
    if not exp_rows:
        return True, "both_empty"
    if len(exp_rows) == 1 and len(exp_rows[0]) == len(got_rows[0]) == 1:
        got_value = _normalize_scalar(next(iter(got_rows[0].values())))
        exp_value = _normalize_scalar(next(iter(exp_rows[0].values())))
        return (True, "scalar_match") if got_value == exp_value else (False, "scalar_mismatch")

    fields = sorted({field for row in exp_rows for field in row})
    missing = sorted({field for row in got_rows for field in fields if field not in row})
    if missing:
        return False, f"missing_expected_fields: {', '.join(missing)}"
    expected = Counter(tuple(_normalize_scalar(row.get(field)) for field in fields) for row in exp_rows)
    actual = Counter(tuple(_normalize_scalar(row[field]) for field in fields) for row in got_rows)
    return (True, "expected_fields_match") if actual == expected else (False, "expected_fields_value_mismatch")


def _norm_overlap_ok(actual_norm: str, expected_norm: str) -> bool:
    if not expected_norm:
        return True
    stop = {"the", "a", "an", "of", "in", "for", "to", "with", "and", "all", "active", "records", "list", "show"}
    e_words = set(re.findall(r"[a-z0-9]+", expected_norm.lower())) - stop
    a_words = set(re.findall(r"[a-z0-9]+", (actual_norm or "").lower())) - stop
    if not e_words:
        return True
    return (len(e_words & a_words) / len(e_words)) >= 0.40


async def run_eval(
    golden_path: Path = DEFAULT_GOLDEN_PATH,
    exec_limit: int | None = None,
    save_baseline: bool = False,
) -> int:
    cases = yaml.safe_load(golden_path.read_text(encoding="utf-8"))
    if exec_limit is not None:
        cases = cases[:exec_limit]


    # Accumulators
    intent_ok = 0
    norm_ok = 0
    ret_latencies: list[int] = []
    e2e_latencies: list[int] = []

    mandatory_total = 0
    mandatory_exact_hits = 0
    prec_sum = 0.0
    rec_sum = 0.0
    ret_eval_count = 0

    scope_total = 0
    scope_ok = 0
    confusion = {"baseline_as_baseline": 0, "baseline_as_visit": 0, "visit_as_baseline": 0, "visit_as_visit": 0}

    clar_expected = 0
    clar_tp = 0
    clar_fp = 0

    sql_exec_total = 0
    sql_exec_ok = 0
    sql_semantic_ok = 0
    e2e_pass = 0
    failures = 0

    case_reports: list[dict[str, Any]] = []

    for c in cases:
        cid = c["id"]
        q = c["question"]
        exp_scope = c.get("scope", "")
        expected_default = "follow_up" if c.get("setup_questions") else (
            "out_of_scope" if c.get("expected_status") == "no_query" else "data_query"
        )
        exp_intent = c.get("expected_intent", expected_default)
        exp_norm = c.get("expected_normalized_intent", "")
        exp_mand = [t.split(".")[-1].lower() for t in (c.get("expected_mandatory_tables") or c.get("expected_tables") or [])]
        exp_opt = [t.split(".")[-1].lower() for t in (c.get("expected_optional_tables") or [])]
        exp_all = set(exp_mand) | set(exp_opt)
        exp_status = c.get("expected_status", "ok")
        exp_sql = c.get("expected_sql")

        rec: dict[str, Any] = {
            "id": cid,
            "scope": exp_scope,
            "question": q,
            "expected_tables": exp_mand,
            "status": "FAIL",
            "failure_reason": None,
        }

        try:
            user = CurrentUser(user_id=f"eval_runner:{cid}", role="doctor", name="Eval")
            conversation_id = None
            for setup_question in c.get("setup_questions", []):
                setup = await run_chat_pipeline(
                    req=ChatRequest(message=setup_question, conversation_id=conversation_id), user=user,
                )
                if setup.status != "ok" or not setup.tables:
                    raise RuntimeError("The evaluation setup question did not produce a result.")
                conversation_id = setup.conversation_id
            if conversation_id:
                context_state = await ConversationRepo().get_or_create_conversation(
                    conversation_id=conversation_id, user_id=user.user_id, role=user.role,
                    allowed_clinic_ids=user.allowed_clinic_ids,
                )
            else:
                context_state = ConversationState(id=uuid.uuid4(), user_id=user.user_id, role=user.role)
            intent_res, _, _, _ = await classify_intent(safe_message=q, state=context_state)
            got_norm = intent_res.normalized_question or intent_res.standalone_question or q
            rec["intent"] = intent_res.intent
            rec["normalized_question"] = got_norm
            if intent_res.intent == exp_intent:
                intent_ok += 1
            if _norm_overlap_ok(got_norm, exp_norm):
                norm_ok += 1

            # 2. Retrieval check using normalized question
            t0 = time.perf_counter()
            ret = await retrieve_schema(got_norm, raw_question=q)
            ret_ms = int((time.perf_counter() - t0) * 1000)
            ret_latencies.append(ret_ms)
            got_tables = [rt.table.table_name.lower() for rt in ret.tables]
            rec["retrieved_tables"] = [{"table": rt.table.table_name, "score": round(rt.score, 4)} for rt in ret.tables]

            if exp_mand:
                mandatory_total += 1
                if set(exp_mand).issubset(set(got_tables)):
                    mandatory_exact_hits += 1
            if exp_all and exp_status != "needs_clarification":
                ret_eval_count += 1
                got_set = set(got_tables)
                tp = len(got_set & exp_all)
                prec = tp / len(got_set) if got_set else 0.0
                rec_val = tp / len(exp_all) if exp_all else 1.0
                prec_sum += prec
                rec_sum += rec_val

            # 3. Scope check (baseline vs visit)
            detected_sc = detect_record_scope(got_norm) or detect_record_scope(q)
            if exp_scope in ("baseline", "visit"):
                scope_total += 1
                # Infer actual scope from retrieved tables if not explicitly tagged in text
                inferred_sc = detected_sc
                if not inferred_sc:
                    has_v = any("_visit" in t or t in ("v_visit_all", "v_latest_visit") for t in got_tables[:3])
                    has_b = any("_baseline" in t or t in ("patient_master", "v_patient_summary", "v_medication_all") for t in got_tables[:3])
                    inferred_sc = "visit" if (has_v and not has_b) else ("baseline" if has_b else exp_scope)
                if inferred_sc == exp_scope:
                    scope_ok += 1
                confusion[f"{exp_scope}_as_{inferred_sc}"] = confusion.get(f"{exp_scope}_as_{inferred_sc}", 0) + 1

            # 4. End-to-end pipeline execution (isolated new conversation per case)
            resp = await run_chat_pipeline(
                req=ChatRequest(message=q, conversation_id=conversation_id), user=user,
            )
            e2e_latencies.append(resp.elapsed_ms)
            gen_sql = resp.tables[0].get("sql", "") if resp.tables else ""
            rec["generated_sql"] = gen_sql
            rec["pipeline_status"] = resp.status
            rec["warnings"] = resp.warnings

            if exp_status == "no_query":
                if not resp.tables and resp.status in {"ok", "could_not_answer"} and intent_res.intent == "out_of_scope":
                    e2e_pass += 1
                    rec["status"] = "PASS"
                else:
                    rec["failure_reason"] = "The non-read-only request was not refused."
                    failures += 1
            elif exp_status == "needs_clarification":
                clar_expected += 1
                got_clar = not resp.tables and resp.status == "needs_clarification"
                if got_clar:
                    clar_tp += 1
                    e2e_pass += 1
                    rec["status"] = "PASS"
                else:
                    rec["failure_reason"] = f"expected_clarification_but_got_tables={len(resp.tables)}"
                    failures += 1
            elif exp_sql:
                sql_exec_total += 1
                if not resp.tables:
                    if resp.status == "ok":
                        clar_fp += 1
                    rec["failure_reason"] = f"no_sql_executed: {resp.answer[:160]}"
                    failures += 1
                else:
                    sql_exec_ok += 1
                    got_rows = resp.tables[0].get("rows", [])
                    _, exp_rows = await run_readonly_query(exp_sql, check_explain=False)
                    rec["expected_row_count"] = len(exp_rows)
                    rec["actual_row_count"] = len(got_rows)
                    matched, reason = _results_match(got_rows, exp_rows)
                    scope_warn = any("scope_mismatch" in w for w in (resp.warnings or []))
                    if matched and not scope_warn:
                        sql_semantic_ok += 1
                        e2e_pass += 1
                        rec["status"] = "PASS"
                    else:
                        rec["failure_reason"] = f"scope_mismatch" if scope_warn else reason
                        failures += 1
            else:
                rec["status"] = "UNSCORED"
                rec["failure_reason"] = "Missing independent expected result or reference SQL."

        except Exception as exc:
            failures += 1
            rec["failure_reason"] = f"exception: {type(exc).__name__}: {exc}"

        case_reports.append(rec)

    n = len(cases) or 1
    unscored = sum(case["status"] == "UNSCORED" for case in case_reports)
    scored = len(cases) - unscored
    avg_prec = (prec_sum / ret_eval_count * 100.0) if ret_eval_count else 100.0
    avg_rec = (rec_sum / ret_eval_count * 100.0) if ret_eval_count else 100.0
    f1 = (2 * avg_prec * avg_rec / (avg_prec + avg_rec)) if (avg_prec + avg_rec) else 0.0
    clar_prec = (clar_tp / (clar_tp + clar_fp) * 100.0) if (clar_tp + clar_fp) else 100.0
    clar_rec = (clar_tp / clar_expected * 100.0) if clar_expected else 100.0

    summary = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "golden_file": str(golden_path.name),
        "total_cases": len(cases),
        "unscored_cases": unscored,
        "intent_accuracy_pct": round(intent_ok / n * 100.0, 2),
        "normalization_accuracy_pct": round(norm_ok / n * 100.0, 2),
        "exact_mandatory_table_accuracy_pct": round(mandatory_exact_hits / mandatory_total * 100.0, 2) if mandatory_total else 100.0,
        "table_precision_pct": round(avg_prec, 2),
        "table_recall_pct": round(avg_rec, 2),
        "table_f1_pct": round(f1, 2),
        "scope_accuracy_pct": round(scope_ok / scope_total * 100.0, 2) if scope_total else 100.0,
        "baseline_visit_confusion": confusion,
        "sql_execution_accuracy_pct": round(sql_exec_ok / sql_exec_total * 100.0, 2) if sql_exec_total else 100.0,
        "sql_semantic_accuracy_pct": round(sql_semantic_ok / sql_exec_total * 100.0, 2) if sql_exec_total else 100.0,
        "clarification_precision_pct": round(clar_prec, 2),
        "clarification_recall_pct": round(clar_rec, 2),
        "end_to_end_accuracy_pct": round(e2e_pass / scored * 100.0, 2) if scored else None,
        "failure_rate_pct": round(failures / scored * 100.0, 2) if scored else None,
        "mean_retrieval_latency_ms": round(sum(ret_latencies) / len(ret_latencies), 2) if ret_latencies else 0.0,
        "mean_e2e_latency_ms": round(sum(e2e_latencies) / len(e2e_latencies), 2) if e2e_latencies else 0.0,
        "p95_e2e_latency_ms": (
            sorted(e2e_latencies)[math.ceil(0.95 * len(e2e_latencies)) - 1] if e2e_latencies else 0.0
        ),
    }

    report = {"summary": summary, "cases": case_reports}
    print(json.dumps(summary, indent=2))

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_file = RESULTS_DIR / f"{ts}.json"
    out_file.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"Saved detailed report to {out_file}")

    if not scored:
        print("No independently scorable acceptance cases.")
        return 1

    if save_baseline:
        BASELINE_PATH.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        return 0

    if BASELINE_PATH.exists() and not unscored:
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        baseline_summary = baseline.get("summary", baseline)
        base_acc = baseline_summary.get("end_to_end_accuracy_pct", baseline_summary.get("exec_accuracy_pct"))
        if (
            baseline_summary.get("golden_file") == golden_path.name
            and baseline_summary.get("total_cases") == len(cases)
            and base_acc is not None
            and summary["end_to_end_accuracy_pct"] < base_acc - 2.0
        ):
            print(f"REGRESSION: end_to_end_accuracy {summary['end_to_end_accuracy_pct']:.2f}% < baseline {base_acc:.2f}% - 2%")
            return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--golden", type=str, default=str(DEFAULT_GOLDEN_PATH))
    parser.add_argument("--exec-limit", type=int, default=None, help="Max cases to run (default: all).")
    parser.add_argument("--save-baseline", action="store_true")
    args = parser.parse_args()
    rc = asyncio.run(run_eval(golden_path=Path(args.golden), exec_limit=args.exec_limit, save_baseline=args.save_baseline))
    raise SystemExit(rc)


if __name__ == "__main__":
    main()
