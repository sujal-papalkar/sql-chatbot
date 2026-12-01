import asyncio

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException

from app.core.auth import CurrentUser, require_clinic_user
from app.core.config import settings
from app.pipeline import ChatRequest, ChatResponse, run_chat_pipeline

router = APIRouter(tags=["Chat"])


@router.post("/chat/query", response_model=ChatResponse)
async def chat_query(
    req: ChatRequest,
    background_tasks: BackgroundTasks,
    user: CurrentUser = Depends(require_clinic_user),
) -> ChatResponse:
    try:
        async with asyncio.timeout(settings.chat_timeout_seconds):
            return await run_chat_pipeline(req=req, user=user, background_tasks=background_tasks)
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail="The chatbot took too long to answer. Please retry your question.",
        ) from exc
