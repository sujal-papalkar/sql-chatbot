import os
import logging
from datetime import datetime
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).parent.parent
EXCEL_USAGE_FILE = BASE_DIR / "token_usage_details.xlsx"
DOCTOR_EXCEL_USAGE_FILE = BASE_DIR / "doctor_token_usage_details.xlsx"
TXT_USAGE_FILE = BASE_DIR / "token_usage_details.txt"
logger = logging.getLogger("sql_chatbot.token_tracker")

# In-memory real-time metrics tracking
SYSTEM_METRICS = {
    "total_queries": 0,
    "successful_queries": 0,
    "failed_queries": 0,
    "clarifications": 0,
    "cache_hits": 0,
    "total_latency_ms": 0.0,
    "total_tokens": 0,
    "total_estimated_cost": 0.0,
}


def record_metric(
    elapsed_ms: float,
    is_success: bool = True,
    is_cached: bool = False,
    is_clarification: bool = False,
    total_tokens: int = 0,
    cost: float = 0.0,
) -> None:
    """Records real-time query metrics for monitoring and health inspection."""
    SYSTEM_METRICS["total_queries"] += 1
    SYSTEM_METRICS["total_latency_ms"] += elapsed_ms
    if is_clarification:
        SYSTEM_METRICS["clarifications"] += 1
    elif is_success:
        SYSTEM_METRICS["successful_queries"] += 1
    else:
        SYSTEM_METRICS["failed_queries"] += 1

    if is_cached:
        SYSTEM_METRICS["cache_hits"] += 1

    SYSTEM_METRICS["total_tokens"] += total_tokens
    SYSTEM_METRICS["total_estimated_cost"] += cost


def get_system_metrics() -> dict:
    """Returns aggregated system metrics and health averages."""
    total = SYSTEM_METRICS["total_queries"]
    avg_latency = (SYSTEM_METRICS["total_latency_ms"] / total) if total > 0 else 0.0
    cache_hit_rate = (SYSTEM_METRICS["cache_hits"] / total * 100) if total > 0 else 0.0
    return {
        "total_queries": total,
        "successful_queries": SYSTEM_METRICS["successful_queries"],
        "failed_queries": SYSTEM_METRICS["failed_queries"],
        "clarifications": SYSTEM_METRICS["clarifications"],
        "cache_hits": SYSTEM_METRICS["cache_hits"],
        "cache_hit_rate_pct": round(cache_hit_rate, 2),
        "avg_latency_ms": round(avg_latency, 2),
        "total_tokens_consumed": SYSTEM_METRICS["total_tokens"],
        "total_estimated_cost_usd": round(SYSTEM_METRICS["total_estimated_cost"], 6),
    }



def _calculate_cost(model_name: str, prompt_tokens: int, completion_tokens: int) -> float:
    m = str(model_name).lower()
    if "flash" in m or "gemini" in m:
        # Google Gemini Flash pricing ($0.075 / 1M input, $0.30 / 1M output)
        input_rate = 0.075 / 1_000_000
        output_rate = 0.30 / 1_000_000
    elif "mini" in m or "4o-mini" in m:
        # OpenAI GPT-4o-mini pricing ($0.15 / 1M input, $0.60 / 1M output)
        input_rate = 0.15 / 1_000_000
        output_rate = 0.60 / 1_000_000
    else:
        # Standard GPT-4o / Pro model pricing
        input_rate = 2.50 / 1_000_000
        output_rate = 10.00 / 1_000_000

    return (prompt_tokens * input_rate) + (completion_tokens * output_rate)


def log_token_usage(
    question: str,
    answer: str,
    sql_tokens: dict,
    nlp_tokens: dict,
    total_records: int,
    is_large_data: bool = False,
    sql_model: str = "gpt-4o-mini",
    nlp_model: str = "gpt-4o-mini",
    routing_method: str = "Keyword / Synonym Matching",
):
    # Remove old txt file if present
    if TXT_USAGE_FILE.exists():
        try:
            TXT_USAGE_FILE.unlink()
        except Exception:
            pass

    sql_prompt = sql_tokens.get("prompt_tokens", 0)
    sql_completion = sql_tokens.get("completion_tokens", 0)
    sql_total = sql_tokens.get("total_tokens", 0)
    is_sql_cached = sql_tokens.get("cached", False)

    nlp_prompt = nlp_tokens.get("prompt_tokens", 0)
    nlp_completion = nlp_tokens.get("completion_tokens", 0)
    nlp_total = nlp_tokens.get("total_tokens", 0)
    is_nlp_cached = nlp_tokens.get("cached", False)

    total_tokens_end = sql_total + nlp_total

    sql_cost = _calculate_cost(sql_model, sql_prompt, sql_completion)
    nlp_cost = _calculate_cost(nlp_model, nlp_prompt, nlp_completion)
    total_cost = sql_cost + nlp_cost

    # Update in-memory metrics
    record_metric(
        elapsed_ms=0.0,
        is_success=True,
        is_cached=is_sql_cached or is_nlp_cached,
        is_clarification="which data do you mean" in answer.lower(),
        total_tokens=total_tokens_end if not (is_sql_cached and is_nlp_cached) else 0,
        cost=total_cost if not (is_sql_cached and is_nlp_cached) else 0.0,
    )

    # Format answer text: if data is large, state record count
    if is_large_data or total_records > 100:
        display_answer = f"[Large dataset: {total_records} total records] {answer[:200]}..." if len(answer) > 200 else f"[Large dataset: {total_records} total records] {answer}"
    else:
        display_answer = answer

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    sql_tag = f" (Model: {sql_model} - CACHED 0 TOKENS)" if is_sql_cached else f" (Model: {sql_model})"
    nlp_tag = f" (Model: {nlp_model} - CACHED 0 TOKENS)" if is_nlp_cached else f" (Model: {nlp_model})"

    # 1. Terminal Output
    log_entry = (
        f"================================================================================\n"
        f"TOKEN & BILLING USAGE DETAILS - [{timestamp}]\n"
        f"================================================================================\n"
        f"Asked Question : {question}\n"
        f"Routing Method : {routing_method}\n"
        f"Given Answer   : {display_answer}\n"
        f"Total Records  : {total_records}\n"
        f"--------------------------------------------------------------------------------\n"
        f"1. SQL Generation{sql_tag}:\n"
        f"   - Prompt Tokens    : {sql_prompt}\n"
        f"   - Completion Tokens: {sql_completion}\n"
        f"   - SQL Total Tokens : {sql_total}\n"
        f"   - Estimated Cost   : ${sql_cost:.6f}\n"
        f"\n"
        f"2. Firing DB Query Records:\n"
        f"   - Total Records Fired/Fetched: {total_records}\n"
        f"\n"
        f"3. NLP Processing{nlp_tag}:\n"
        f"   - Prompt Tokens    : {nlp_prompt}\n"
        f"   - Completion Tokens: {nlp_completion}\n"
        f"   - NLP Total Tokens : {nlp_total}\n"
        f"   - Estimated Cost   : ${nlp_cost:.6f}\n"
        f"\n"
        f"--------------------------------------------------------------------------------\n"
        f"TOTAL OPENAI TOKENS USED : {total_tokens_end}\n"
        f"TOTAL ESTIMATED COST ($) : ${total_cost:.6f}\n"
        f"Saved To Excel File      : token_usage_details.xlsx\n"
        f"================================================================================\n\n"
    )
    print(log_entry, flush=True)

    # 2. Append to Excel File (token_usage_details.xlsx) — tokenized question & token counts only (no detokenized answers)
    row_data = {
        "Timestamp": timestamp,
        "Asked Question (Tokenized)": question,
        "Routing Method": routing_method,
        "Total Records Fired": total_records,
        "SQL Model": sql_model,
        "SQL Prompt Tokens": sql_prompt if not is_sql_cached else 0,
        "SQL Completion Tokens": sql_completion if not is_sql_cached else 0,
        "SQL Total Tokens": sql_total if not is_sql_cached else 0,
        "SQL Cost ($)": round(sql_cost, 6) if not is_sql_cached else 0.0,
        "NLP Model": nlp_model,
        "NLP Prompt Tokens": nlp_prompt if not is_nlp_cached else 0,
        "NLP Completion Tokens": nlp_completion if not is_nlp_cached else 0,
        "NLP Total Tokens": nlp_total if not is_nlp_cached else 0,
        "NLP Cost ($)": round(nlp_cost, 6) if not is_nlp_cached else 0.0,
        "Total Tokens": total_tokens_end if (not is_sql_cached and not is_nlp_cached) else 0,
        "Total Estimated Cost ($)": round(total_cost, 6) if (not is_sql_cached and not is_nlp_cached) else 0.0,
    }

    try:
        new_df = pd.DataFrame([row_data])
        if EXCEL_USAGE_FILE.exists():
            existing_df = pd.read_excel(EXCEL_USAGE_FILE)
            updated_df = pd.concat([existing_df, new_df], ignore_index=True)
        else:
            updated_df = new_df

        updated_df.to_excel(EXCEL_USAGE_FILE, index=False)
        logger.info("Saved token & billing usage to token_usage_details.xlsx")

        # Also append to doctor token usage file if query is clinical/doctor related
        doc_keywords = ["patient", "diagnosis", "diabetes", "comorbidit", "medication", "chemo", "radiation", "ayurvedic", "allopathy", "female", "male", "age", "treatment"]
        if any(k in str(question).lower() for k in doc_keywords):
            try:
                if DOCTOR_EXCEL_USAGE_FILE.exists():
                    doc_existing = pd.read_excel(DOCTOR_EXCEL_USAGE_FILE, sheet_name="Doctor Historical Log")
                    doc_updated = pd.concat([doc_existing, new_df], ignore_index=True)
                else:
                    doc_updated = new_df

                with pd.ExcelWriter(DOCTOR_EXCEL_USAGE_FILE, engine="openpyxl", mode="a" if DOCTOR_EXCEL_USAGE_FILE.exists() else "w", if_sheet_exists="replace") as writer:
                    doc_updated.to_excel(writer, sheet_name="Doctor Historical Log", index=False)
                logger.info("Appended doctor query usage to doctor_token_usage_details.xlsx")
            except Exception as doc_err:
                logger.debug("Doctor usage file append skipped/error: %s", doc_err)
    except Exception as e:
        logger.error("Failed to save to token_usage_details.xlsx: %s", e)
