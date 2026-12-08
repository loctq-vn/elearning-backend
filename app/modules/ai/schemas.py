"""AI request, response, and retrieval schemas (Spec 08 §4.1–4.4, §5.1; Spec 11 §8, §10.1–10.2)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class AISourceOut(BaseModel):
    """Citation source returned by AI Q&A and retrieval (Spec 08 §4.1)."""

    model_config = ConfigDict(from_attributes=True)

    chunk_id: UUID
    text: str
    start_time: float = Field(ge=0.0)
    end_time: float = Field(ge=0.0)
    relevance_score: float | None = Field(default=None, ge=0.0, le=1.0)


class AskAIRequest(BaseModel):
    """Payload for asking the lesson-scoped AI Tutor (Spec 08 §4.1)."""

    question: str = Field(description="Câu hỏi của học viên (5–500 ký tự)")
    video_position_seconds: float = Field(
        ge=0.0,
        description="Vị trí video hiện tại (giây) dùng để khoanh vùng ngữ cảnh RAG",
    )
    chat_history_ids: list[UUID] | None = Field(
        default=None,
        description="Danh sách ID tin nhắn trước trong phiên chat nếu cần ngữ cảnh multi-turn",
    )


class AskAIResponse(BaseModel):
    """Response payload returned by AI Tutor Q&A (Spec 08 §4.1, Phụ lục F.1–F.2)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    answer: str
    sources: list[AISourceOut]
    processing_time: float = Field(ge=0.0)
    questions_remaining: int = Field(ge=0)
    daily_limit: int = Field(ge=1)
    is_out_of_scope: bool


class ChatMessageOut(BaseModel):
    """Single message item in lesson AI chat history (Spec 08 §4.2)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    role: Literal["user", "ai"]
    content: str
    sources: list[AISourceOut] | None = None
    is_out_of_scope: bool | None = None
    feedback: Literal["up", "down"] | None = None
    created_at: datetime


class ChatHistoryResponse(BaseModel):
    """Paginated lesson AI chat history + current daily Q&A quota (Spec 08 §4.2)."""

    data: list[ChatMessageOut]
    total: int = Field(ge=0)
    questions_remaining: int = Field(ge=0)
    daily_limit: int = Field(ge=1)


class SuggestedQuestionsResponse(BaseModel):
    """Suggested question chips for a lesson (Spec 08 §4.3)."""

    data: list[str]


class AIFeedbackRequest(BaseModel):
    """Thumbs-up/down feedback payload for an AI answer (Spec 08 §4.4)."""

    feedback: Literal["up", "down"] = Field(
        description="Đánh giá chất lượng câu trả lời AI ('up' hoặc 'down')"
    )


class AIFeedbackResponse(BaseModel):
    """Confirmation payload returned after recording AI answer feedback (Spec 08 §4.4)."""

    message_id: UUID
    feedback: Literal["up", "down"]
    message: str = "Cảm ơn phản hồi của bạn."


class KeyTimestampOut(BaseModel):
    """Highlighted timestamp segment inside an AI lesson/chapter summary (Spec 08 §5.1)."""

    label: str
    start_time: float = Field(ge=0.0)
    end_time: float = Field(ge=0.0)


class SummarizeRequest(BaseModel):
    """Payload for requesting a lesson or chapter AI summary (Spec 08 §5.1)."""

    scope: Literal["full", "chapter"] = "full"
    chapter_id: UUID | None = None
    force_regenerate: bool = False


class SummarizeResponse(BaseModel):
    """AI summary payload with key timestamps, cache status, and daily quota (Spec 08 §5.1)."""

    summary: str
    key_timestamps: list[KeyTimestampOut]
    is_cached: bool
    generated_at: datetime
    summaries_remaining: int = Field(ge=0)
    daily_limit: int = Field(ge=1)
