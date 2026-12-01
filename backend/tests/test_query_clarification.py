from datetime import datetime, timezone

from app.conversation.intent import make_query_clarification
from app.conversation.models import PendingAction
from app.llm.schemas import SQLGenerationResult


def test_query_clarification_carries_request_and_previous_decisions():
    response = SQLGenerationResult(
        status="needs_clarification",
        clarification_field="output.kind",
        clarification_question="Would you like a count or a list?",
        clarification_options=["Count", "List", "Count", " "],
    )
    pending = make_query_clarification(
        response, "Show patients matching both criteria", {"conditions.operator": "AND"},
    )
    assert pending is not None
    restored = PendingAction.model_validate_json(pending.model_dump_json())
    assert restored.question_ref == "Show patients matching both criteria"
    assert restored.clarification_answers == {"conditions.operator": "AND"}
    assert restored.clarification_field == "output.kind"
    assert [option.value for option in restored.options] == ["Count", "List"]
    assert restored.expires_at > datetime.now(timezone.utc)


def test_already_answered_field_cannot_generate_another_clarification():
    response = SQLGenerationResult(
        status="needs_clarification",
        clarification_field=" CONDITIONS.OPERATOR ",
        clarification_question="Should the two criteria both apply?",
    )
    assert make_query_clarification(response, "Count patients", {"conditions.operator": "AND"}) is None


def test_group_request_rejects_clarification_even_with_a_new_field_key():
    response = SQLGenerationResult(
        status="needs_clarification",
        clarification_field="conditions.type",
        clarification_question="Which type should be included?",
    )
    assert make_query_clarification(
        response, "List products of any type in both filters", {}, has_group_scope=True,
    ) is None
