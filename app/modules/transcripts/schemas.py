"""Transcripts request and response schemas (Spec 08 §2.7, §9.6, Spec 09 §3.3)."""

from __future__ import annotations

import math
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class TranscriptSegmentResponse(BaseModel):
    """Schema for an individual timestamped subtitle segment."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    transcript_id: UUID
    segment_index: int = Field(..., ge=0, description="Sequential index starting at 0")
    start_time: float = Field(..., ge=0.0, description="Start time in seconds")
    end_time: float = Field(..., gt=0.0, description="End time in seconds (strictly > start_time)")
    text: str = Field(..., min_length=1, description="Transcribed text segment")
    created_at: datetime


class TranscriptResponse(BaseModel):
    """Schema for a complete lesson transcript with ordered segments."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    lesson_id: UUID
    video_id: UUID | None = None
    language: str = "vi"
    version: int = 1
    created_at: datetime
    updated_at: datetime
    segments: list[TranscriptSegmentResponse] = []


class TranscriptSegmentItem(BaseModel):
    """Subtitle segment item matching Contract 08 §2.7 & §9.6a."""

    start: float = Field(..., ge=0.0, description="Thời điểm bắt đầu (giây)")
    end: float = Field(..., gt=0.0, description="Thời điểm kết thúc (giây)")
    text: str = Field(..., description="Nội dung phụ đề")


class AdminTranscriptDetailResponse(BaseModel):
    """Response for GET /api/admin/lessons/{lesson_id}/transcript (Contract 08 §9.6a)."""

    transcript_id: UUID
    lesson_id: UUID
    segments: list[TranscriptSegmentItem] = Field(default_factory=list)
    hls_stream_url: str = ""


class TranscriptEditSegment(BaseModel):
    """Editable subtitle segment payload matching Contract 08 §9.6b."""

    start: float = Field(..., ge=0.0, description="Thời điểm bắt đầu (giây)")
    end: float = Field(..., gt=0.0, description="Thời điểm kết thúc (giây)")
    text: str = Field(..., description="Nội dung (1–1000 ký tự)")

    @field_validator("text")
    @classmethod
    def validate_text_length(cls, value: str) -> str:
        """Trim whitespace and enforce 1–1000 character rule."""
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 1000:
            raise ValueError("Nội dung phụ đề phải từ 1 đến 1000 ký tự.")
        return cleaned

    @model_validator(mode="after")
    def validate_time_bounds(self) -> TranscriptEditSegment:
        """Ensure timestamps are finite and end > start."""
        if not (math.isfinite(self.start) and math.isfinite(self.end)):
            raise ValueError("Mốc thời gian phải là số hợp lệ.")
        if self.end <= self.start:
            raise ValueError("Thời điểm kết thúc (end) phải lớn hơn thời điểm bắt đầu (start).")
        return self


class TranscriptUpdateRequest(BaseModel):
    """Request payload for PUT /api/admin/transcripts/{transcript_id} (Contract 08 §9.6b)."""

    segments: list[TranscriptEditSegment] = Field(
        ...,
        description="Toàn bộ danh sách segment sau chỉnh sửa",
    )


class TranscriptUpdateResponse(BaseModel):
    """Response for PUT /api/admin/transcripts/{transcript_id} (Contract 08 §9.6b)."""

    message: str = "Transcript đã cập nhật."
    reindexing_triggered: bool
