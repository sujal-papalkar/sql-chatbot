from datetime import datetime, timedelta, timezone
import uuid
import pytest

from app.conversation.models import PendingAction, PendingOption, Turn
from app.conversation.repo import ConversationRepo
from app.llm.schemas import CarriedFilters
from scripts.run_migrations import run_migrations


@pytest.mark.asyncio
async def test_conversation_crud_and_isolation():
    await run_migrations()
    repo = ConversationRepo()
    c1 = uuid.uuid4()
    c2 = uuid.uuid4()

    await repo.get_or_create_conversation(conversation_id=c1, user_id="doc_1", role="doctor", title="Conv 1")
    await repo.get_or_create_conversation(conversation_id=c2, user_id="doc_1", role="doctor", title="Conv 2")

    try:
        # Cross-user ownership check
        with pytest.raises(PermissionError):
            await repo.get_or_create_conversation(conversation_id=c1, user_id="other_doc", role="doctor")

        # Save turns + results to c1 and c2 independently
        t1_id = uuid.uuid4()
        t2_id = uuid.uuid4()
        await repo.save_turn(Turn(id=t1_id, conversation_id=c1, idx=0, role="assistant", text_tokenized="Result 1", row_count=1))
        await repo.save_turn_results(t1_id, [{"title": "T1", "columns": ["a"], "rows": [{"a": 1}]}])
        await repo.update_conversation_state(
            conversation_id=c1,
            last_result_turn_id=t1_id,
            update_last_result=True,
            pending_action=PendingAction(
                type="offer_export",
                options=[PendingOption(label="PDF", value="pdf")],
                question_ref="q1",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            ),
            carried_filters=CarriedFilters(clinic="RAC"),
        )

        await repo.save_turn(Turn(id=t2_id, conversation_id=c2, idx=0, role="assistant", text_tokenized="Result 2", row_count=2))
        await repo.save_turn_results(t2_id, [{"title": "T2", "columns": ["b"], "rows": [{"b": 2}, {"b": 3}]}])
        await repo.update_conversation_state(conversation_id=c2, last_result_turn_id=t2_id, update_last_result=True)

        s1 = await repo.get_or_create_conversation(conversation_id=c1, user_id="doc_1", role="doctor")
        s2 = await repo.get_or_create_conversation(conversation_id=c2, user_id="doc_1", role="doctor")

        assert s1.last_result_turn_id == t1_id
        assert s2.last_result_turn_id == t2_id
        assert s1.carried_filters.clinic == "RAC"
        assert s1.pending_action is not None and s1.pending_action.type == "offer_export"
        assert s2.pending_action is None

        res1 = await repo.load_turn_results(s1.last_result_turn_id)
        res2 = await repo.load_turn_results(s2.last_result_turn_id)
        assert res1[0]["rows"] == [{"a": 1}]
        assert len(res2[0]["rows"]) == 2
    finally:
        await repo.delete_conversation(c1, "doc_1")
        await repo.delete_conversation(c2, "doc_1")
