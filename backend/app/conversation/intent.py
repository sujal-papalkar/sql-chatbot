"""
Intent step: deterministic rules first (pending actions, export commands, first-turn skip),
then LLM call #1 with structured output when needed.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from app.conversation.export_intent import detect_export_intent
from app.conversation.models import ConversationState, PendingAction, PendingOption
from app.conversation.noise import NoiseReport, analyze_noise
from app.core.config import settings
from app.llm.client import LLMCallMeta, llm_client
from app.llm.prompts import INTENT_SYSTEM_PROMPT
from app.llm.schemas import CarriedFilters, IntentResult, PlannerOutput, SQLGenerationResult, SubQuestionItem


def make_query_clarification(
    result: SQLGenerationResult,
    question: str,
    answers: dict[str, str],
    *,
    has_group_scope: bool = False,
) -> PendingAction | None:
    field = result.clarification_field.strip().lower()
    prompt = result.clarification_question.strip()
    if result.status != "needs_clarification" or not field or not prompt or field in answers or has_group_scope:
        return None
    options = dict.fromkeys(option.strip() for option in result.clarification_options)
    return PendingAction(
        type="clarify_query",
        question_ref=question,
        clarification_field=field,
        clarification_question=prompt,
        clarification_answers=answers,
        options=[PendingOption(label=choice, value=choice) for choice in options if choice],
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )


_ORDINAL_MAP = {
    "1": 0, "1st": 0, "first": 0, "one": 0,
    "2": 1, "2nd": 1, "second": 1, "two": 1,
    "3": 2, "3rd": 2, "third": 2, "three": 2,
    "4": 3, "4th": 3, "fourth": 3, "four": 3,
    "5": 4, "5th": 4, "fifth": 4, "five": 4,
}

_AFFIRMATIVES = {"yes", "y", "yeah", "yep", "yup", "ok", "okay", "sure", "confirm"}
_PURE_GREETING_RE = re.compile(
    r"^\s*(?:hi|hello|hey|namaste|namaskar|good\s+(?:morning|afternoon|evening)|help|what\s+can\s+you\s+do)\s*[!?.]*\s*$",
    re.IGNORECASE,
)


def is_pending_active(pending: PendingAction | None, now: datetime | None = None) -> bool:
    if pending is None:
        return False
    cur = now or datetime.now(timezone.utc)
    exp = pending.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp > cur


def resolve_pending_action(
    message: str,
    pending: PendingAction | None,
    raw_token_values: dict[str, str] | None = None,
    now: datetime | None = None,
) -> PendingOption | None:
    """Deterministically resolves a user reply against an active PendingAction."""
    if not is_pending_active(pending, now) or pending is None or not pending.options:
        return None

    clean = message.strip().lower()
    words = re.findall(r"[a-z0-9\-]+", clean)
    if not words:
        return None

    # 1. Single-option confirmation ("yes", "ok", "sure")
    if clean in _AFFIRMATIVES and len(pending.options) == 1:
        return pending.options[0]

    # 2. "last one" / "last"
    if "last" in words and len(words) <= 3:
        return pending.options[-1]

    # 3. Ordinal words ("the second one", "2", "first")
    for w in words:
        if w in _ORDINAL_MAP:
            idx = _ORDINAL_MAP[w]
            if 0 <= idx < len(pending.options):
                return pending.options[idx]

    # 4. Exact value / RCC / label substring match (also check detokenized values if PII-masked)
    candidates_to_check = [clean]
    if raw_token_values:
        for tok, raw_val in raw_token_values.items():
            if tok.lower() in clean:
                candidates_to_check.append(raw_val.strip().lower())

    matched: list[PendingOption] = []
    for opt in pending.options:
        val_l = opt.value.lower()
        lbl_l = opt.label.lower()
        for cand in candidates_to_check:
            if cand == val_l or cand == lbl_l or (len(cand) >= 3 and (cand in lbl_l or cand in val_l)):
                matched.append(opt)
                break

    if len(matched) == 1:
        return matched[0]
    return None


async def classify_intent(
    *,
    safe_message: str,
    state: ConversationState,
    raw_token_values: dict[str, str] | None = None,
    catalog_version: str = "",
) -> tuple[IntentResult, PendingOption | None, LLMCallMeta | None, NoiseReport | None]:
    """
    Step 3 of the pipeline:
      1. Deterministic export detection (including pending offer_export).
      2. Deterministic pending_action resolution (confirm_patient / clarify_table / confirm_value).
      3. Noise check (A2): skip LLM call #1 on first message ONLY when noise_score < NOISE_THRESHOLD.
      4. Otherwise -> LLM call #1 (structured IntentResult with normalization + spans).
    """
    exp = detect_export_intent(safe_message, state.pending_action)
    if exp.is_export:
        return (
            IntentResult(
                intent="export",
                standalone_question=safe_message,
                normalized_question=safe_message,
                carried_filters=state.carried_filters,
                export_format=exp.format,
                confidence=1.0,
            ),
            None,
            None,
            None,
        )

    if state.pending_action and state.pending_action.type in ("confirm_patient", "clarify_table", "confirm_value"):
        resolved_opt = resolve_pending_action(
            safe_message, state.pending_action, raw_token_values=raw_token_values
        )
        if resolved_opt is not None:
            q_ref = state.pending_action.question_ref or safe_message
            if state.pending_action.type == "confirm_patient":
                standalone = f"{q_ref} (selected patient: {resolved_opt.value})"
            elif state.pending_action.type == "confirm_value":
                raw_term = resolved_opt.meta.get("raw", "")
                standalone = q_ref.replace(raw_term, resolved_opt.value) if raw_term and raw_term in q_ref else f"{q_ref} ({resolved_opt.value})"
            else:
                standalone = f"{q_ref} ({resolved_opt.label})"
            return (
                IntentResult(
                    intent="clarification_answer",
                    standalone_question=standalone,
                    normalized_question=standalone,
                    carried_filters=state.carried_filters,
                    confidence=1.0,
                ),
                resolved_opt,
                None,
                None,
            )

    if _PURE_GREETING_RE.match(safe_message or ""):
        return (
            IntentResult(
                intent="meta",
                standalone_question=safe_message,
                normalized_question=safe_message,
                carried_filters=state.carried_filters,
                confidence=1.0,
            ),
            None,
            None,
            None,
        )

    noise_rep = await analyze_noise(safe_message, catalog_version=catalog_version)

    # Always run LLM intent/normalization for non-trivial queries so abbreviations,
    # informal terms ("sugar", "BP"), regional languages, spans, and scope are handled consistently.

    # Build compact tokenized turn history (up to last 6 turns)
    turn_lines = []
    for t in state.turns[-6:]:
        role_lbl = "User" if t.role == "user" else "Assistant"
        snippet = (
            t.text_tokenized[:300]
            if t.role == "user"
            else "Previous turn failed." if t.error else f"Previous turn returned {t.row_count} rows."
        )
        if t.standalone_question and t.role == "user":
            snippet = f"{snippet} [standalone: {t.standalone_question}]"
        turn_lines.append(f"{role_lbl}: {snippet}")

    pending = state.pending_action
    clarification_context = ""
    if pending and pending.type == "clarify_query" and pending.expires_at > datetime.now(timezone.utc):
        clarification_context = "\nActive Query Clarification: " + pending.model_dump_json(
            include={"question_ref", "clarification_question", "clarification_field", "options", "clarification_answers"},
        )

    user_prompt = (
        f"Recent Conversation:\n" + ("\n".join(turn_lines) if turn_lines else "(none)") + "\n\n"
        f"Current Active Filters: {state.carried_filters.model_dump_json(exclude={'patient_reg', 'patient_id'})}\n"
        f"Noise Analysis: score={noise_rep.noise_score}, near_known={noise_rep.near_known_tokens}, unknown={noise_rep.unknown_tokens}, transliteration={noise_rep.is_transliteration}\n"
        f"{clarification_context}\nLatest User Message: {safe_message}"
    )

    result, meta = await llm_client.parse_structured(
        task="intent",
        system_prompt=INTENT_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        response_model=IntentResult,
        temperature=0.0,
        max_tokens=600,
    )
    if not result.normalized_question:
        result.normalized_question = result.standalone_question

    # Only standalone queries should drop filters inherited from earlier turns.
    if result.intent == "data_query":
        cf = result.carried_filters
        raw_l = safe_message.lower()
        result.carried_filters = CarriedFilters(
            clinic=cf.clinic if (cf.clinic and cf.clinic.lower() in raw_l) else None,
            gender=cf.gender if (cf.gender and cf.gender.lower() in raw_l) else None,
            city=cf.city if (cf.city and cf.city.lower() in raw_l) else None,
            date_range=cf.date_range if (cf.date_range and any(w in raw_l for w in cf.date_range.lower().split())) else None,
            include_inactive=cf.include_inactive if any(k in raw_l for k in ("inactive", "deleted", "archived")) else False,
            include_missing=cf.include_missing if any(k in raw_l for k in ("without", "missing", "no ", "none")) else False,
        )

    return result, None, meta, noise_rep


IntentContext = tuple[IntentResult, PendingOption | None, LLMCallMeta | None, NoiseReport | None]


def plan_independent_sections(intent: IntentResult, *, has_shared_conditions: bool) -> PlannerOutput | None:
    if not intent.independent_sections or has_shared_conditions:
        return None
    parts = [
        SubQuestionItem(id=str(index), question=section.standalone_question.strip())
        for index, section in enumerate(intent.sections[:4], 1)
        if section.standalone_question.strip()
    ]
    return PlannerOutput(sub_questions=parts) if len(parts) > 1 else None
