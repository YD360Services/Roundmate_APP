"""
RoundMate Support AI REST API endpoint.
Requires authentication and enforces strict per-user sliding-window rate limits.
"""

from typing import List
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.core.deps import get_current_user
from app.core.rate_limiter import rate_limit
from app.db.models import User
from app.services.product_guide import ProductGuide, load_product_guide
from app.services.support_assistant import (
    MAX_HISTORY_TURNS,
    MAX_MESSAGE_CHARS,
    SupportChatTurn,
    answer_support_question,
)

router = APIRouter(
    prefix="/support",
    tags=["Support AI"],
    dependencies=[Depends(get_current_user)],
)


class SupportChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=MAX_MESSAGE_CHARS)
    history: List[SupportChatTurn] = Field(default_factory=list, max_length=MAX_HISTORY_TURNS)


class SupportChatResponse(BaseModel):
    reply: str
    blocked: bool = False


@router.post(
    "/chat",
    response_model=SupportChatResponse,
    dependencies=[
        Depends(rate_limit(max_requests=10, window_seconds=60, key_prefix="support_chat_min")),
        Depends(rate_limit(max_requests=60, window_seconds=3600, key_prefix="support_chat_hr")),
    ],
)
async def support_chat(
    payload: SupportChatRequest,
    current_user: User = Depends(get_current_user),
):
    """Answer user questions about RoundMate AI using official product documentation and guardrails."""
    reply, blocked = await answer_support_question(
        message=payload.message,
        history=payload.history,
    )
    return SupportChatResponse(reply=reply, blocked=blocked)


@router.get(
    "/guide",
    response_model=ProductGuide,
    dependencies=[Depends(rate_limit(max_requests=30, window_seconds=60, key_prefix="support_guide_min"))],
)
async def support_guide() -> ProductGuide:
    """User-facing product guide (single source shared with Support AI), split into sections."""
    return load_product_guide()
