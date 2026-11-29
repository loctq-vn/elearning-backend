"""Transcript and vector reindexing worker (Spec 09 §9.1, Spec 11 §11.2)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.schema import PipelineStep, PipelineStepRecord
from app.modules.videos.repository import VideoRepository

logger = logging.getLogger("worker.reindex")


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
    """Claims pending INDEX pipeline steps for chunking and embedding (extended in Phase D3)."""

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
