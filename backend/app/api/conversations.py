import uuid
from fastapi import APIRouter, Depends, HTTPException, status

from app.conversation.repo import ConversationRepo
from app.core.auth import CurrentUser, require_clinic_user
from app.pii.vault import PIIVaultStore

router = APIRouter(tags=["Conversations"])


@router.get("/conversations")
async def list_conversations(user: CurrentUser = Depends(require_clinic_user)):
    repo = ConversationRepo()
    return {"conversations": await repo.list_conversations(user.user_id, role=user.role, allowed_clinic_ids=user.allowed_clinic_ids)}


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: uuid.UUID,
    user: CurrentUser = Depends(require_clinic_user),
):
    repo = ConversationRepo()
    try:
        detail = await repo.get_conversation_detail(
            conversation_id, user.user_id, role=user.role, allowed_clinic_ids=user.allowed_clinic_ids,
        )
    except PermissionError:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized to view this conversation")
    if detail is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")

    vault = PIIVaultStore()
    pii = await vault.load_tokenizer(conversation_id)
    for t in detail.get("turns", []):
        t["text"] = pii.detokenize_text(t.pop("text_tokenized", ""))
    return detail


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: uuid.UUID,
    user: CurrentUser = Depends(require_clinic_user),
):
    repo = ConversationRepo()
    deleted = await repo.delete_conversation(conversation_id, user.user_id)
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    return {"status": "deleted", "conversation_id": str(conversation_id)}
