import json
import uuid
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.catalog.linking import demote_learned_links, record_learned_confirmation
from app.conversation.repo import ConversationRepo
from app.core.auth import CurrentUser, require_clinic_user
from app.core.db import get_pool
from app.pii.guard import PIITokenizer

router = APIRouter(tags=["Feedback"])


class FeedbackRequest(BaseModel):
    turn_id: uuid.UUID
    rating: int = Field(ge=-1, le=5)
    comment: str | None = None


@router.post("/feedback")
async def submit_feedback(
    req: FeedbackRequest,
    user: CurrentUser = Depends(require_clinic_user),
):
    pii = PIITokenizer()
    safe_comment = pii.tokenize_text(req.comment) if req.comment else None
    repo = ConversationRepo()
    fid = await repo.save_feedback(
        turn_id=req.turn_id,
        user_id=user.user_id,
        rating=req.rating,
        comment_tokenized=safe_comment,
    )

    # Learning loop (A6): promote or demote auto-accepted links from this turn
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT filters FROM chatbot.turns WHERE id = $1;", req.turn_id)
        if row and row["filters"]:
            f_obj = json.loads(row["filters"]) if isinstance(row["filters"], str) else row["filters"]
            links = f_obj.get("linked_entities", []) if isinstance(f_obj, dict) else []
            if req.rating >= 1:
                for lk in links:
                    await record_learned_confirmation(
                        raw_term=lk.get("raw", ""),
                        resolved_type=lk.get("entity_type", "value"),
                        resolved_value=lk.get("resolved_value", ""),
                        target_table=lk.get("target_table", ""),
                        target_column=lk.get("target_column", ""),
                        is_thumbs_up=True,
                    )
            elif req.rating <= 0:
                await demote_learned_links([lk.get("raw", "") for lk in links if lk.get("raw")])
    except Exception:
        pass

    return {"status": "ok", "feedback_id": str(fid)}
