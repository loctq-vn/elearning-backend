"""Transcripts business services (Spec 08 §9.6, Spec 09 §3.3, §5.4, Spec 11 §5, §11.2)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.ai.whisper import WhisperSegmentResult
from app.adapters.storage import S3StorageAdapter, StorageConnectionError, video_hls_master_key
from app.core.config import settings
from app.core.errors import AppError
from app.db.models.schema import VideoOverallStatus
from app.modules.lessons.repository import LessonRepository
from app.modules.transcripts.repository import TranscriptRepository
from app.modules.transcripts.schemas import (
    AdminTranscriptDetailResponse,
    TranscriptResponse,
    TranscriptSegmentItem,
    TranscriptSegmentResponse,
    TranscriptUpdateRequest,
    TranscriptUpdateResponse,
)
from app.workers.reindex import trigger_reindex_request


class TranscriptService:
    """Coordinates transcript queries, edits, versioning, and reindex triggers."""

    def __init__(
        self,
        db: AsyncSession,
        repo: TranscriptRepository | None = None,
        storage: S3StorageAdapter | None = None,
    ) -> None:
        self.db = db
        self.repo = repo or TranscriptRepository(db)
        self.lesson_repo = LessonRepository(db)
        self.storage = storage or S3StorageAdapter(settings)

    async def get_transcript_for_lesson(self, lesson_id: UUID) -> TranscriptResponse | None:
        """Retrieve full transcript and segments for a lesson."""
        transcript = await self.repo.get_by_lesson_id(lesson_id)
        if not transcript:
            return None

        segments = await self.repo.get_segments_by_transcript_id(transcript.id)
        segment_dtos = [TranscriptSegmentResponse.model_validate(seg) for seg in segments]

        return TranscriptResponse(
            id=transcript.id,
            lesson_id=transcript.lesson_id,
            video_id=transcript.video_id,
            language=transcript.language,
            version=transcript.version,
            created_at=transcript.created_at,
            updated_at=transcript.updated_at,
            segments=segment_dtos,
        )

    async def save_initial_transcription(
        self,
        *,
        lesson_id: UUID,
        video_id: UUID | None,
        language: str = "vi",
        segments: list[WhisperSegmentResult],
    ) -> TranscriptResponse:
        """Persist newly generated transcript segments and return response DTO."""
        transcript = await self.repo.save_transcription(
            lesson_id=lesson_id,
            video_id=video_id,
            language=language,
            segments=segments,
        )
        await self.db.commit()
        return await self.get_transcript_for_lesson(transcript.lesson_id)  # type: ignore[return-value]

    async def get_admin_transcript(self, lesson_id: UUID) -> AdminTranscriptDetailResponse:
        """Fetch transcript and preview HLS URL for admin editor (Contract 08 §9.6a)."""
        lesson_with_video = await self.lesson_repo.get_lesson_with_video(lesson_id)
        if not lesson_with_video:
            raise AppError(
                status_code=404,
                code="LESSON_NOT_FOUND",
                message="Không tìm thấy bài giảng.",
            )

        _, video = lesson_with_video
        transcript = await self.repo.get_by_lesson_id(lesson_id)
        if not transcript:
            raise AppError(
                status_code=404,
                code="TRANSCRIPT_NOT_FOUND",
                message="Bài giảng chưa có transcript.",
            )

        segments = await self.repo.get_segments_by_transcript_id(transcript.id)
        segment_items = [
            TranscriptSegmentItem(start=seg.start_time, end=seg.end_time, text=seg.text)
            for seg in segments
        ]

        hls_stream_url = ""
        if video is not None:
            if video.hls_master_url:
                hls_stream_url = video.hls_master_url
            elif video.overall_status == VideoOverallStatus.COMPLETED:
                try:
                    hls_stream_url = self.storage.public_url(video_hls_master_key(str(video.id)))
                except StorageConnectionError:
                    hls_stream_url = ""

        return AdminTranscriptDetailResponse(
            transcript_id=transcript.id,
            lesson_id=lesson_id,
            segments=segment_items,
            hls_stream_url=hls_stream_url,
        )

    async def update_transcript(
        self,
        transcript_id: UUID,
        payload: TranscriptUpdateRequest,
    ) -> TranscriptUpdateResponse:
        """Update transcript segments, bump version & trigger reindex only on text changes (§9.6b)."""
        transcript = await self.repo.get_by_id(transcript_id)
        if not transcript:
            raise AppError(
                status_code=404,
                code="TRANSCRIPT_NOT_FOUND",
                message="Không tìm thấy transcript.",
            )

        existing_segments = await self.repo.get_segments_by_transcript_id(transcript.id)
        old_texts = [seg.text.strip() for seg in existing_segments]
        new_texts = [seg.text.strip() for seg in payload.segments]
        text_changed = old_texts != new_texts

        await self.repo.replace_segments_and_maybe_bump_version(
            transcript=transcript,
            segments=[(seg.start, seg.end, seg.text) for seg in payload.segments],
            bump_version=text_changed,
        )

        if text_changed:
            video_id = transcript.video_id
            if video_id is None:
                video = await self.lesson_repo.get_lesson_video(transcript.lesson_id)
                video_id = video.id if video is not None else None

            await trigger_reindex_request(
                self.db,
                lesson_id=transcript.lesson_id,
                transcript_id=transcript.id,
                transcript_version=transcript.version,
                video_id=video_id,
            )

        await self.db.commit()

        return TranscriptUpdateResponse(
            message="Transcript đã cập nhật.",
            reindexing_triggered=text_changed,
        )
