"""Admin transcript management endpoints (Contract 08 §9.6)."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import require_admin
from app.db.models.schema import User
from app.db.session import get_db_session
from app.modules.transcripts.schemas import (
    AdminTranscriptDetailResponse,
    TranscriptUpdateRequest,
    TranscriptUpdateResponse,
)
from app.modules.transcripts.service import TranscriptService

router = APIRouter(tags=["transcripts"])


@router.get(
    "/admin/lessons/{lesson_id}/transcript",
    response_model=AdminTranscriptDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Admin: lấy transcript bài giảng (Contract 08 §9.6a)",
)
async def get_admin_lesson_transcript(
    lesson_id: UUID,
    _: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
) -> AdminTranscriptDetailResponse:
    """Lấy danh sách segment transcript và URL preview HLS cho trang quản trị."""
    return await TranscriptService(db).get_admin_transcript(lesson_id)


@router.put(
    "/admin/transcripts/{transcript_id}",
    response_model=TranscriptUpdateResponse,
    status_code=status.HTTP_200_OK,
    summary="Admin: cập nhật transcript bài giảng (Contract 08 §9.6b)",
)
async def update_admin_transcript(
    transcript_id: UUID,
    payload: TranscriptUpdateRequest,
    _: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
) -> TranscriptUpdateResponse:
    """Cập nhật transcript; chỉ tăng version và kích hoạt reindex nếu nội dung text thay đổi."""
    return await TranscriptService(db).update_transcript(transcript_id, payload)
