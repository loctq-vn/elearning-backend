"""Transcript and vector reindexing worker (Spec 09 §9.1, Spec 11 §11.2)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.ai.embeddings import EmbeddingProvider
from app.db.models.schema import PipelineStep, PipelineStepRecord, StepStatus, VideoOverallStatus
from app.db.session import async_session_factory
from app.modules.ai.repository import AIRepository
from app.modules.ai.service import AIIndexingService, IndexingResult
from app.modules.videos.repository import VideoRepository

logger = logging.getLogger("worker.reindex")

BACKOFF_INTERVALS = [30, 120, 600]
MAX_ATTEMPTS = 3
RETENTION_DAYS = 7


@dataclass(frozen=True, slots=True)
class ReindexJob:
    """Represents a pending vector re-indexing request for an updated transcript."""

    lesson_id: UUID
    transcript_id: UUID
    transcript_version: int
    video_id: UUID | None = None
    pipeline_step_id: UUID | None = None


async def trigger_reindex_request(
    db: AsyncSession,
    *,
    lesson_id: UUID,
    transcript_id: UUID,
    transcript_version: int,
    video_id: UUID | None = None,
) -> ReindexJob:
    """Queue vector re-indexing for a new transcript version without deactivating old chunks.

    Existing active ``lesson_chunks`` and ``chunk_embeddings`` remain ``is_active=True``
    until the D3 indexing pipeline builds and validates the new version's vectors.
    """
    pipeline_step: PipelineStepRecord | None = None
    if video_id is not None:
        video_repo = VideoRepository(db)
        pipeline_step = await video_repo.reset_index_step_for_reindex(video_id)

    job = ReindexJob(
        lesson_id=lesson_id,
        transcript_id=transcript_id,
        transcript_version=transcript_version,
        video_id=video_id,
        pipeline_step_id=pipeline_step.id if pipeline_step else None,
    )
    logger.info(
        "Triggered reindex request for lesson=%s transcript=%s version=%d video=%s step=%s",
        job.lesson_id,
        job.transcript_id,
        job.transcript_version,
        job.video_id,
        job.pipeline_step_id,
    )
    return job


class ReindexWorker:
    """Claims and executes pending INDEX pipeline steps for chunking and embedding."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
        embedding_adapter: EmbeddingProvider | None = None,
        indexing_service: AIIndexingService | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.indexing_service = indexing_service or AIIndexingService(
            session_factory=session_factory,
            embedding_adapter=embedding_adapter,
        )

    async def claim_next_reindex_step(
        self,
        db: AsyncSession,
        *,
        video_id: UUID | None = None,
    ) -> PipelineStepRecord | None:
        """Atomically claim the next pending INDEX step."""
        repo = VideoRepository(db)
        return await repo.claim_next_pending_step(
            video_id=video_id,
            allowed_steps=[PipelineStep.INDEX],
        )

    async def process_claimed_step(self, video_id: UUID) -> IndexingResult:
        """Execute chunking, embedding, and atomic version activation for ``video_id``."""
        async with self.session_factory() as session:
            video = await VideoRepository(session).get_video_by_id(video_id)
            if video is None:
                raise ValueError(f"Video {video_id} does not exist")
            lesson_id = video.lesson_id

        return await self.indexing_service.index_lesson_transcript(lesson_id)

    async def run_once(self, *, video_id: UUID | None = None) -> bool:
        """Claim a single pending INDEX step, execute it, and update step/video status."""
        async with self.session_factory() as session:
            step_record = await self.claim_next_reindex_step(session, video_id=video_id)
            if step_record is None:
                return False
            claimed_job_id = step_record.id
            target_video_id = step_record.video_id
            attempt_count = step_record.attempt_count
            await session.commit()

        try:
            await self.process_claimed_step(target_video_id)
            async with self.session_factory() as session:
                repo = VideoRepository(session)
                await repo.mark_step_success(claimed_job_id)
                steps = await repo.get_pipeline_steps(target_video_id)
                if steps and all(s.status == StepStatus.COMPLETED for s in steps):
                    video = await repo.get_video_by_id(target_video_id)
                    if video is not None:
                        now = datetime.now(timezone.utc)
                        video.overall_status = VideoOverallStatus.COMPLETED
                        video.completed_at = video.completed_at or now
                        video.updated_at = now
                await session.commit()
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc!s}"
            logger.error("INDEX job %s failed: %s", claimed_job_id, error_msg)
            async with self.session_factory() as session:
                repo = VideoRepository(session)
                if attempt_count < MAX_ATTEMPTS:
                    idx = min(max(0, attempt_count - 1), len(BACKOFF_INTERVALS) - 1)
                    await repo.mark_step_failure(
                        claimed_job_id,
                        error_msg,
                        backoff_seconds=BACKOFF_INTERVALS[idx],
                    )
                else:
                    await repo.mark_step_failure(claimed_job_id, error_msg, backoff_seconds=None)
                await session.commit()

        return True

    async def cleanup_expired_chunks(self, *, retention_days: int = RETENTION_DAYS) -> int:
        """Remove inactive chunks and embeddings older than ``retention_days`` (Spec 11 §11.2)."""
        async with self.session_factory() as session:
            deleted = await AIRepository(session).delete_inactive_chunks_older_than(
                retention_days=retention_days
            )
            if deleted > 0:
                await session.commit()
                logger.info(
                    "Cleaned up %d expired inactive chunks older than %d days.",
                    deleted,
                    retention_days,
                )
            return deleted
