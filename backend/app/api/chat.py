from fastapi import APIRouter, BackgroundTasks, Depends

from app.core.auth import CurrentUser, require_clinic_user
from app.pipeline import ChatRequest, ChatResponse, run_chat_pipeline

router = APIRouter(tags=["Chat"])


@router.post("/chat/query", response_model=ChatResponse)
async def chat_query(
    req: ChatRequest,
    background_tasks: BackgroundTasks,
    user: CurrentUser = Depends(require_clinic_user),
) -> ChatResponse:
    return await run_chat_pipeline(req=req, user=user, background_tasks=background_tasks)
