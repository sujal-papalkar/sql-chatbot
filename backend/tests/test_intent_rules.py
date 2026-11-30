from datetime import datetime, timedelta, timezone
import uuid
import pytest

from app.conversation.intent import classify_intent, resolve_pending_action
from app.conversation.models import ConversationState, PendingAction, PendingOption


def _pending_patients(expired: bool = False) -> PendingAction:
    delta = timedelta(minutes=-1) if expired else timedelta(minutes=10)
    return PendingAction(
        type="confirm_patient",
        options=[
            PendingOption(label="RCC-RAC-2026-002: Suresh Ramrao Patil (Satara)", value="RCC-RAC-2026-002", meta={"patient_id": 2}),
            PendingOption(label="RCC-DWC-2026-004: Shweta Manoj Patil (Thane)", value="RCC-DWC-2026-004", meta={"patient_id": 4}),
        ],
        question_ref="Diagnosis of <PERSON_1>",
        expires_at=datetime.now(timezone.utc) + delta,
    )


def test_resolve_pending_ordinal_and_rcc():
    p = _pending_patients()
    assert resolve_pending_action("the first one", p).value == "RCC-RAC-2026-002"
    assert resolve_pending_action("the second one", p).value == "RCC-DWC-2026-004"
    assert resolve_pending_action("2", p).value == "RCC-DWC-2026-004"
    assert resolve_pending_action("RCC-DWC-2026-004", p).value == "RCC-DWC-2026-004"
    assert resolve_pending_action("Satara", p).value == "RCC-RAC-2026-002"


def test_resolve_pending_single_option_yes():
    p = PendingAction(
        type="confirm_patient",
        options=[PendingOption(label="Anil Joshi (RCC-001)", value="RCC-001", meta={"patient_id": 1})],
        question_ref="Diagnosis of Anil",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    assert resolve_pending_action("yes", p).value == "RCC-001"


def test_expired_pending_action_ignored():
    p = _pending_patients(expired=True)
    assert resolve_pending_action("the second one", p) is None


@pytest.mark.asyncio
async def test_first_message_skips_llm_call():
    state = ConversationState(id=uuid.uuid4(), user_id="u1", role="doctor")
    intent_res, opt, meta, _ = await classify_intent(safe_message="hello", state=state)
    assert intent_res.intent == "meta"
    assert opt is None
    assert meta is None


@pytest.mark.asyncio
async def test_pending_patient_answer_skips_llm_call():
    state = ConversationState(
        id=uuid.uuid4(),
        user_id="u1",
        role="doctor",
        pending_action=_pending_patients(),
    )
    intent_res, opt, meta, _ = await classify_intent(safe_message="the second one", state=state)
    assert intent_res.intent == "clarification_answer"
    assert opt is not None and opt.value == "RCC-DWC-2026-004"
    assert meta is None
