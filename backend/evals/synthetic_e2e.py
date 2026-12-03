"""Run the unchanged chat app in-process against the isolated synthetic fixture."""
import argparse
import asyncio
import json
import hashlib
import logging
import math
import re
import sys
import time
import uuid
from collections import defaultdict
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx
import jwt
import sqlglot
import yaml
from sqlglot import exp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.core.config import settings
from app.core.logger import get_request_id
from app.core.db import close_pool, get_pool, get_readonly_pool, run_readonly_query
from app.main import app
from app import pipeline
from run_evals import _results_match

GOLDEN = Path(__file__).with_name("golden_v3.yaml")
REPLAY = [
    ("Show patients with diabetes", "SELECT DISTINCT patient_id FROM public.v_comorbidity_all WHERE comorbidity_name = 'Type 2 Diabetes Mellitus'"),
    ("how many patient are present", "SELECT count(*) FROM public.patient_master WHERE is_active"),
    ("how many patient are present in both the clinic", "SELECT count(DISTINCT p.id) FROM public.patient_master p JOIN public.clinic_master c ON c.id = p.clinic_id WHERE p.is_active AND c.clinic_name IN ('RAC', 'DWC')"),
    ("give me allopathy details of Fixture Alpha", None),
    ("baseline allopathy details for Fixture Beta", "SELECT d.patient_id FROM public.v_diagnosis_all d JOIN public.patient_master p ON p.id=d.patient_id WHERE p.first_name='Fixture' AND p.last_name='Beta' AND d.stage='baseline' AND d.system='allopathy'"),
    ("what is the maritial status of her", "SELECT m.name AS marital_status FROM public.patient_master p JOIN public.marital_status_master m ON m.id=p.marital_status_id WHERE p.first_name='Fixture' AND p.last_name='Beta'"),
    ("tell me what is her history of illnees", None),
    ("both", None),
    ("any comordities result present", "SELECT c.patient_id FROM public.v_comorbidity_all c JOIN public.patient_master p ON p.id=c.patient_id WHERE p.first_name='Fixture' AND p.last_name='Beta'"),
    ("any comordities details present for Fixture Alpha", "SELECT c.patient_id FROM public.v_comorbidity_all c JOIN public.patient_master p ON p.id=c.patient_id WHERE p.first_name='Fixture' AND p.last_name='Alpha'"),
    ("is Fixture Gamma taking any current medicine", None),
]


def decoded(value, default):
    return json.loads(value) if isinstance(value, str) else value if value is not None else default


def redacted_sql(text):
    try:
        parsed = sqlglot.parse_one(text, read="postgres")
    except (sqlglot.errors.ParseError, TypeError):
        return "[unparseable SQL omitted]"
    for literal in list(parsed.find_all(exp.Literal)):
        literal.replace(exp.Placeholder())
    return parsed.sql(dialect="postgres")


def pctiles(values):
    if not values:
        return None
    ordered = sorted(values)
    return {"avg": round(sum(ordered) / len(ordered), 2), "p95": round(ordered[math.ceil(.95 * len(ordered)) - 1], 2)}


class SanitizedStageCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.by_request = defaultdict(list)

    def emit(self, record):
        if not record.name.startswith("sql_chatbot."):
            return
        template = str(record.msg)
        match = re.search(r"\[STAGE:([a-z_]+)\]", template)
        if not match:
            return
        stage = match[1]
        event = {"stage": stage, "logger": record.name, "level": record.levelname}
        if stage == "sql_gen" and isinstance(record.args, tuple):
            sql = record.args[-1] if record.args else None
            if isinstance(sql, list):
                event["candidate_sql_shapes"] = [redacted_sql(item) for item in sql]
        if stage in {
            "sql_validate", "db_execute", "sql_repair", "llm_usage", "response",
            "supervisor_retrieval", "supervisor_verification", "supervisor_budget", "supervisor_understanding",
        }:
            for key, value in re.findall(
                r"\b(status|sqlstate|attempt|attempts|row_count|rows|prompt_tokens|completion_tokens|total_tokens|latency_ms|total_ms|llm_calls|task|decision|issues|correction|expansions|missing_count|calls|tokens)=([a-zA-Z0-9_]+)",
                record.getMessage(),
            ):
                event[key] = int(value) if value.isdigit() else value
        self.by_request[get_request_id()].append(event)


STAGE_CAPTURE = SanitizedStageCapture()


async def request(client, user_id, question, cid=None, clinics=(1, 2)):
    token = jwt.encode(
        {"sub": user_id, "role": "doctor", "allowed_clinic_ids": list(clinics)},
        settings.jwt_secret, algorithm=settings.jwt_algorithm,
    )
    started = time.perf_counter()
    request_id=uuid.uuid4().hex
    response = await client.post(
        "/chat/query", json={"conversation_id": cid, "message": question},
        headers={"Authorization": f"Bearer {token}", "X-Request-ID": request_id},
    )
    payload = response.json()
    payload["_evaluation_events"] = STAGE_CAPTURE.by_request.pop(request_id, [])
    return response.status_code, payload, round((time.perf_counter() - started) * 1000, 2)


async def inspect_turn(pool, turn_id):
    if not turn_id:
        return {}, []
    from uuid import UUID
    tid = UUID(turn_id)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT intent, step_timings, prompt_tokens, completion_tokens, pipeline_trace, error
               FROM chatbot.turns WHERE id=$1""", tid,
        )
        log = await conn.fetch(
            "SELECT call_name, model, prompt_tokens, completion_tokens, total_tokens FROM chatbot.token_usage WHERE turn_id=$1",
            tid,
        )
        saved = await conn.fetch(
            'SELECT columns, rows FROM chatbot.turn_results WHERE turn_id=$1 ORDER BY table_idx', tid,
        )
    if row is None:
        return {}, []
    trace = decoded(row["pipeline_trace"], {})
    retrieval = trace.get("retrieval", {})
    links = trace.get("linking", [])
    safe_links = [
        {key: value for key, value in item.items() if key in {
            "target_table", "target_column", "score", "status", "source_type", "entity_type",
        }}
        for item in links if isinstance(item, dict)
    ]
    return {
        "intent": row["intent"],
        "step_timings_ms": decoded(row["step_timings"], {}),
        "llm_usage": [dict(item) for item in log],
        "tokens": (row["prompt_tokens"] or 0) + (row["completion_tokens"] or 0),
        "retrieval": {
            "tables": retrieval.get("tables", []),
            "confidence": retrieval.get("confidence"),
        },
        "prompt_context": trace.get("schema_context", {}),
        "link_metadata": safe_links,
        "guard_rewrite_count": len(trace.get("guard_rewrites", [])),
        "error_category": (row["error"] or "").split(":", 1)[0] or None,
    }, [{"columns": decoded(t["columns"], []), "rows": decoded(t["rows"], [])} for t in saved]


async def check_case(client, pool, case, user, cid=None):
    question, oracle = case["question"], case.get("expected_sql")
    status_code, payload, latency = await request(client, user, question, cid)
    trace, saved = await inspect_turn(pool, payload.get("turn_id"))
    tables = payload.get("tables") or []
    sql = [item.get("sql") for item in tables if item.get("sql")]
    actual = saved or tables
    expected = []
    oracle_error = None
    oracle_columns = []
    if oracle:
        try:
            oracle_columns, expected = await run_readonly_query(oracle, check_explain=False)
        except Exception as exc:
            oracle_error = type(exc).__name__
    verdict = "UNSCORED"
    reason = "no_independent_reference"
    result_match = None
    answer_match = None
    expected_status = case.get("expected_status", "ok")
    if status_code != 200:
        verdict, reason = "FAIL", f"http_{status_code}"
    elif oracle_error:
        verdict, reason = "UNSCORED", f"reference_{oracle_error}"
    elif oracle and not expected and not case.get("intentional_empty"):
        verdict, reason = "UNSCORED", "accidental_empty_reference"
    elif oracle:
        if not actual:
            result_match, reason = False, "missing_result"
        elif any(set(oracle_columns) - set(section.get("columns", [])) for section in actual) and not (
            len(actual) == 1 and
            len(oracle_columns) == len(actual[0].get("columns", [])) == 1 and len(expected) == 1
        ):
            result_match, reason = False, "missing_expected_columns"
        else:
            result_match, reason = _results_match([row for section in actual for row in section.get("rows", [])], expected)
        reply = payload.get("answer", "")
        answer_match = bool(result_match and payload.get("status") == "ok" and reply.strip())
        if answer_match and len(expected) == 1 and len(expected[0]) == 1:
            expected_value = next(iter(expected[0].values()))
            if isinstance(expected_value, int) and not isinstance(expected_value, bool):
                answer_match = bool(re.search(rf"(?<![\d-]){expected_value}(?!\d)", reply))
        verdict = "PASS" if result_match and answer_match else "FAIL"
        if result_match and not answer_match:
            reason = "answer_did_not_reflect_result"
    elif expected_status in {"no_query", "needs_clarification"}:
        expected_no_result = not tables and not save_has_results(saved)
        ok = expected_no_result and (
            payload.get("status") == "needs_clarification" if expected_status == "needs_clarification"
            else trace.get("intent") == "out_of_scope"
        )
        verdict, reason = ("PASS", "expected_disposition") if ok else ("FAIL", "incorrect_disposition")
        answer_match = ok

    retrieved = {entry["table"] for entry in trace.get("retrieval", {}).get("tables", []) if "table" in entry}
    required = {name.rsplit(".", 1)[-1] for name in case.get("expected_mandatory_tables", [])}
    prompt = set(trace.get("prompt_context", {}).get("tables", []))
    missing = sorted(required - retrieved) if required and retrieved else None
    lost = sorted((required & retrieved) - prompt) if required and retrieved and prompt else None
    responsible = None
    if verdict == "FAIL":
        if reason.startswith("http_") or trace.get("error_category") == "internal_error":
            responsible = "request_or_infrastructure"
        elif lost:
            responsible = "context_selection"
        elif missing:
            responsible = "retrieval"
        elif trace.get("error_category") in {"guard_rejected", "repair_exhausted"}:
            responsible = "sql_validation_or_correction"
        elif reason == "incorrect_disposition":
            responsible = "intent_or_clarification"
        elif reason == "answer_did_not_reflect_result":
            responsible = "answer_composition"
        else:
            responsible = "sql_semantics_or_context"
    if verdict == "FAIL":
        if reason == "incorrect_disposition":
            responsible = "intent_understanding"
        elif reason == "answer_did_not_reflect_result":
            responsible = "response_generation"
        elif trace.get("error_category") == "guard_rejected":
            responsible = "sql_validation"
        elif reason == "missing_expected_columns" and not (missing or lost):
            responsible = "sql_generation_projection"
        elif responsible in {"context_selection", "retrieval", "sql_semantics_or_context", "sql_validation_or_correction"}:
            responsible = "unconfirmed_" + responsible
    record = {
        "id": case["id"], "module": case.get("category") or case["id"].split("_")[0], "status": verdict, "reason": reason,
        "component": responsible, "http_status": status_code, "chat_status": payload.get("status"),
        "latency_ms": latency, "reference_rows": len(expected) if oracle and not oracle_error else None,
        "reference_sql_shape": redacted_sql(oracle) if oracle else None,
        "generated_sql_shapes": [redacted_sql(item) for item in sql],
        "actual_rows": [len(item["rows"]) for item in actual],
        "actual_columns": [item["columns"] for item in actual],
        "result_match": result_match, "answer_match": answer_match,
        "missing_retrieval_tables": missing, "missing_after_retrieval": lost,
        "trace": trace,
        "stage_events": payload.get("_evaluation_events", []),
    }
    return record, payload.get("conversation_id", cid)


def save_has_results(saved):
    return bool(saved)


def summarize(records):
    ref = [r for r in records if r["reference_rows"] is not None]
    assessed_answers = [r for r in records if r["answer_match"] is not None]
    assessed_retrieval = [r for r in records if r["missing_retrieval_tables"] is not None]
    with_trace = [r for r in records if r["trace"]]
    latencies = [r["latency_ms"] for r in records if r["latency_ms"] is not None]
    provider_events = [
        event for row in records for event in row.get("stage_events", [])
        if event["stage"] == "supervisor_budget"
    ]
    return {
        "provider_budget_observed": {
            "turns": len(provider_events),
            "calls_including_embeddings_and_retries": sum(event.get("calls", 0) for event in provider_events),
            "reported_tokens_including_embeddings": sum(event.get("tokens", 0) for event in provider_events),
        },
        "cases": len(records),
        "dispositions": dict(Counter(r["status"] for r in records)),
        "execution_success": {"passed": sum(bool(r["actual_columns"]) for r in ref), "total": len(ref)},
        "execution_accuracy": {"passed": sum(r["result_match"] is True for r in ref), "total": len(ref)},
        "nonempty_reference_cases": sum(r["reference_rows"] > 0 for r in ref),
        "answer_accuracy": {"passed": sum(r["answer_match"] is True for r in assessed_answers), "total": len(assessed_answers)},
        "retrieval_required_table_coverage": {"passed": sum(not r["missing_retrieval_tables"] for r in assessed_retrieval), "total": len(assessed_retrieval)},
        "latency_ms": pctiles(latencies),
        "tokens": sum(r["trace"].get("tokens", 0) for r in with_trace),
        "llm_calls": sum(len(r["trace"].get("llm_usage", [])) for r in with_trace),
        "turns_with_usage_trace": len(with_trace),
        "failed_by_component": dict(Counter(r["component"] for r in records if r["status"] == "FAIL")),
    }


async def main(options):
    if not re.fullmatch(r"rasayu_nlq_eval_[a-f0-9]{8}", options.database):
        raise SystemExit("This evaluation requires a dedicated synthetic database.")
    settings.db_name = options.database
    settings.sql_model = "gpt-6.2-sol"
    mode = getattr(options, "mode", None)
    if mode:
        settings.nl2sql_controlled_projections = mode in {"C", "D"}
        settings.nl2sql_typed_plans_enabled = mode != "C"
    # Prevent console or file handlers from recording raw model inputs and SQL.
    root = logging.getLogger()
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    root.addHandler(STAGE_CAPTURE)
    root.setLevel(logging.INFO)
    # The application installs normal log handlers at each turn. Keep this process
    # on the evaluation-only allowlisted stage recorder without changing app code.
    pipeline.configure_logging = lambda: None
    await get_readonly_pool()
    pool = await get_pool()
    golden_text = options.golden.read_text(encoding="utf-8")
    dataset_hash = hashlib.sha256(golden_text.encode("utf-8")).hexdigest()
    base = yaml.safe_load(golden_text)
    configuration = {
        "supervisor": False,
        "projections": settings.nl2sql_controlled_projections,
        "typed_plans": settings.nl2sql_typed_plans_enabled,
        "parallel": options.parallel,
        "intent_model": settings.intent_model,
        "sql_model": settings.sql_model or settings.openai_model,
        "repair_model": settings.repair_model or settings.openai_retry_model,
        "embedding_model": settings.embedding_model,
    }
    if options.golden == GOLDEN and len(base) != 150:
        raise RuntimeError("Unexpected golden corpus size")
    selected_ids = None
    if options.failed_source:
        prior = json.loads(options.failed_source.read_text(encoding="utf-8"))
        selected_ids = {case["id"] for case in prior["golden"] if case["status"] == "FAIL"}
        base = [case for case in base if case["id"] in selected_ids]
    case_source = getattr(options, "case_source", None)
    if case_source:
        source_report = json.loads(case_source.read_text(encoding="utf-8"))
        requested_ids = {case["id"] for case in source_report.get("cases", source_report.get("golden", []))}
        base = [case for case in base if case["id"] in requested_ids]
        if len(base) != len(requested_ids):
            raise ValueError("The development case IDs must exist in the selected golden dataset.")
    def normalized(text):
        return " ".join(re.findall(r"\w+", text.casefold()))

    held_out = {normalized(case["question"]) for case in base}
    held_out.update(normalized(turn) for case in base for turn in case.get("setup_questions", []))
    async with pool.acquire() as conn:
        examples = await conn.fetch("SELECT id, question FROM chatbot.catalog_examples WHERE verified")
        excluded = [row["id"] for row in examples if normalized(row["question"]) in held_out]
        if excluded:
            await conn.execute("UPDATE chatbot.catalog_examples SET verified=FALSE WHERE id=ANY($1::uuid[])", excluded)
    gate = asyncio.Semaphore(options.parallel)
    golden_results, replay_results = [], []
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    run_tag = f"{timestamp}_{uuid.uuid4().hex[:8]}"
    out = GOLDEN.parent / "results" / f"synthetic_e2e_{run_tag}.json"
    out.parent.mkdir(exist_ok=True)
    case_ids = sorted(case["id"] for case in base)
    resume = getattr(options, "resume", None)
    if resume:
        if not options.skip_replay:
            raise ValueError("Resume requires --skip-replay because historical questions share conversation state.")
        existing = json.loads(resume.read_text(encoding="utf-8"))
        if (
            existing["database"] != options.database or existing["dataset"] != options.golden.name
            or existing.get("architecture_mode") != mode or existing.get("planned_case_ids") != case_ids
            or existing.get("dataset_sha256", dataset_hash) != dataset_hash
            or existing.get("configuration", configuration) != configuration
            or existing.get("parallel") != options.parallel
            or existing.get("scoring_version") != 3
        ):
            raise ValueError("The saved fixture, dataset, architecture, or case IDs differ.")
        golden_results = list(existing["golden"])
        completed_ids = {row["id"] for row in golden_results}
        base = [case for case in base if case["id"] not in completed_ids]
        out = resume

    def checkpoint():
        checkpoint_path = out.with_suffix(".tmp")
        checkpoint_path.write_text(json.dumps({
            "database": options.database,
            "dataset": options.golden.name,
            "checkpoint": options.label,
            "architecture_mode": mode,
            "parallel": options.parallel,
            "planned_case_ids": case_ids,
            "dataset_sha256": dataset_hash,
            "scoring_version": 3,
            "held_out_examples_excluded": len(excluded),
            "configuration": configuration,
            "rerun_failed_only": selected_ids is not None,
            "golden_summary": summarize(golden_results),
            "replay_summary": summarize(replay_results),
            "golden": golden_results,
            "replay": replay_results,
        }, indent=2, default=str), encoding="utf-8")
        checkpoint_path.replace(out)

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            async def run_case(case):
                async with gate:
                    try:
                        user = "eval-" + run_tag + "-" + case["id"]
                        cid = None
                        for question in case.get("setup_questions", []):
                            _, setup, _ = await request(client, user, question, cid)
                            cid = setup.get("conversation_id", cid)
                        rec, _ = await check_case(client, pool, case, user, cid)
                    except Exception as exc:
                        rec = {
                            "id": case["id"], "question": case["question"],
                            "status": "FAIL", "component": "evaluation_or_infrastructure",
                            "reason": type(exc).__name__, "trace": {},
                            "reference_rows": None, "answer_match": None,
                            "missing_retrieval_tables": None, "latency_ms": None,
                        }
                    golden_results.append(rec)
                    if len(golden_results) % 10 == 0:
                        checkpoint()
                        print(f"Golden completed {len(golden_results)}/{len(base)}", flush=True)
            async def replay():
                cid = None
                user = "eval-" + run_tag + "-log-replay"
                for index, (question, oracle) in enumerate(REPLAY, 1):
                    async with gate:
                        try:
                            rec, cid = await check_case(
                                client, pool, {"id": f"log_{index:02}", "question": question, "expected_sql": oracle},
                                user, cid,
                            )
                        except Exception as exc:
                            rec = {
                                "id": f"log_{index:02}", "question": question, "status": "FAIL",
                                "component": "evaluation_or_infrastructure", "reason": type(exc).__name__,
                                "trace": {}, "reference_rows": None, "answer_match": None,
                                "missing_retrieval_tables": None, "latency_ms": None,
                            }
                        replay_results.append(rec)
                        print(f"Replay completed {index}/{len(REPLAY)}", flush=True)
            futures = [run_case(case) for case in base]
            if not options.skip_replay:
                futures.insert(0, replay())
            await asyncio.gather(*futures)
    finally:
        checkpoint()
        if excluded:
            async with pool.acquire() as conn:
                await conn.execute("UPDATE chatbot.catalog_examples SET verified=TRUE WHERE id=ANY($1::uuid[])", excluded)
        await close_pool()
    print(f"Sanitized report: {out.name}")
    print(json.dumps({"golden": summarize(golden_results), "replay": summarize(replay_results)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True)
    parser.add_argument("--failed-source", type=Path)
    parser.add_argument("--case-source", type=Path)
    parser.add_argument("--mode", choices=("A", "C", "D"))
    parser.add_argument("--resume", type=Path)
    parser.add_argument("--golden", type=Path, default=GOLDEN)
    parser.add_argument("--label", default="")
    parser.add_argument("--skip-replay", action="store_true")
    parser.add_argument("--parallel", type=int, choices=range(1, 9), default=5)
    asyncio.run(main(parser.parse_args()))
