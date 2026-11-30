"""AI request, response, and retrieval schemas (Spec 08 §4.1, Spec 11 §8, §10.1)."""

from __future__ import annotations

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
