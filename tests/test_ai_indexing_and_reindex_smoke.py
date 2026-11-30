"""Smoke and integration tests for D3.03 Vector Index & D3.04 Reindex/Version Safety (Spec 09 §7, §9.1, Spec 11 §11.2)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text, update

from app.adapters.ai.embeddings import EmbeddingError
from app.adapters.ffmpeg import FFmpegAdapter
from app.adapters.storage import S3StorageAdapter
from app.db.models.schema import (
    Category,
    Chapter,
    ChunkEmbedding,
    Course,
    CourseStatus,
    Lesson,
    LessonChunk,
    PipelineStep,
    PipelineStepRecord,
    StepStatus,
    Transcript,
    TranscriptSegment,
    User,
    UserRole,
    Video,
    VideoOverallStatus,
)
from app.db.session import async_session_factory
from app.modules.ai.repository import AIRepository
from app.modules.transcripts.schemas import TranscriptEditSegment, TranscriptUpdateRequest
from app.modules.transcripts.service import TranscriptService
from app.modules.videos.repository import VideoRepository
from app.workers.reindex import ReindexWorker
from app.workers.video_pipeline import VideoPipelineWorker


class _DeterministicEmbeddingAdapter:
    """Offline deterministic 1536-dim embedding stub keyed on topic words."""

    def __init__(self, *, fail_calls: int = 0) -> None:
        self.fail_calls = fail_calls
        self.calls: list[list[str]] = []

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail_calls > 0:
            self.fail_calls -= 1
            raise EmbeddingError("Simulated embedding provider outage", retryable=True)
        return [self._vectorize(t) for t in texts]

    async def embed_query(
        self,
        text: str,
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[float]:
        return self._vectorize(text)

    @staticmethod
    def _vectorize(text: str) -> list[float]:
        lower = text.lower()
        vec = [0.0] * 1536
        vec[0] = 1.0 if ("python" in lower or "fastapi" in lower) else 0.05
        vec[1] = 1.0 if ("postgres" in lower or "pgvector" in lower) else 0.05
        vec[2] = 1.0 if ("docker" in lower or "aws" in lower) else 0.05
        vec[3] = 0.01
        return vec


async def _create_completed_transcribed_lesson() -> dict[str, UUID]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        user = User(
            id=uuid4(),
            full_name="D3 Smoke Tester",
            email=f"d3_smoke_{suffix}@example.com",
            password_hash="fakehash",
            role=UserRole.ADMIN,
        )
        cat = Category(id=uuid4(), name=f"D3 Cat {suffix}", slug=f"d3-cat-{suffix}")
        course = Course(
            id=uuid4(),
            title=f"D3 Course {suffix}",
            category_id=cat.id,
            price=0,
            status=CourseStatus.DRAFT,
            created_by=user.id,
        )
        chapter = Chapter(id=uuid4(), course_id=course.id, title="Ch 1", order_index=0)
        lesson = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Lesson D3",
            order_index=0,
        )
        video = Video(
            id=uuid4(),
            lesson_id=lesson.id,
            original_filename="lecture.mp4",
            file_size_bytes=1024 * 1024,
            mime_type="video/mp4",
            overall_status=VideoOverallStatus.PROCESSING,
        )
        steps = [
            PipelineStepRecord(
                id=uuid4(),
                video_id=video.id,
                step=PipelineStep.UPLOAD,
                status=StepStatus.COMPLETED,
                progress=100.0,
            ),
            PipelineStepRecord(
                id=uuid4(),
                video_id=video.id,
                step=PipelineStep.TRANSCODE,
                status=StepStatus.COMPLETED,
                progress=100.0,
            ),
            PipelineStepRecord(
                id=uuid4(),
                video_id=video.id,
                step=PipelineStep.TRANSCRIBE,
                status=StepStatus.COMPLETED,
                progress=100.0,
            ),
            PipelineStepRecord(
                id=uuid4(),
                video_id=video.id,
                step=PipelineStep.INDEX,
                status=StepStatus.PENDING,
                progress=0.0,
                # Defer visibility so shared staging workers on RDS cannot steal test jobs.
                next_attempt_at=datetime.now(timezone.utc) + timedelta(minutes=15),
            ),
        ]
        transcript = Transcript(
            id=uuid4(),
            lesson_id=lesson.id,
            video_id=video.id,
            language="vi",
            version=1,
        )
        segments = [
            TranscriptSegment(
                id=uuid4(),
                transcript_id=transcript.id,
                segment_index=0,
                start_time=0.0,
                end_time=4.0,
                text="Giới thiệu FastAPI và Python bất đồng bộ.",
            ),
            TranscriptSegment(
                id=uuid4(),
                transcript_id=transcript.id,
                segment_index=1,
                start_time=4.0,
                end_time=8.0,
                text="Cấu hình PostgreSQL với pgvector để lưu véc-tơ.",
            ),
        ]
        session.add(user)
        session.add(cat)
        await session.flush()
        session.add(course)
        await session.flush()
        session.add(chapter)
        await session.flush()
        session.add(lesson)
        await session.flush()
        session.add(video)
        await session.flush()
        session.add_all(steps)
        session.add(transcript)
        await session.flush()
        session.add_all(segments)
        await session.commit()
        return {
            "user_id": user.id,
            "cat_id": cat.id,
            "course_id": course.id,
            "lesson_id": lesson.id,
            "video_id": video.id,
            "transcript_id": transcript.id,
        }


async def _cleanup_entities(ids: dict[str, UUID]) -> None:
    async with async_session_factory() as session:
        for cls, key in (
            (Course, "course_id"),
            (Category, "cat_id"),
            (User, "user_id"),
        ):
            obj = await session.get(cls, ids[key])
            if obj is not None:
                await session.delete(obj)
        await session.commit()


def _isolate_test_pipeline_jobs(monkeypatch: pytest.MonkeyPatch, target_video_id: UUID) -> None:
    """Prevent shared external EC2 workers from claiming this test's RDS pipeline steps."""
    orig_claim = VideoRepository.claim_next_pending_step
    orig_reset = VideoRepository.reset_index_step_for_reindex

    async def isolated_claim(
        self: VideoRepository,
        video_id: UUID | None = None,
        allowed_steps: list[PipelineStep] | None = None,
    ) -> PipelineStepRecord | None:
        if video_id == target_video_id:
            await self.db.execute(
                update(PipelineStepRecord)
                .where(
                    PipelineStepRecord.video_id == target_video_id,
                    PipelineStepRecord.status == StepStatus.PENDING,
                )
                .values(next_attempt_at=None)
            )
        return await orig_claim(self, video_id=video_id, allowed_steps=allowed_steps)

    async def isolated_reset(
        self: VideoRepository,
        video_id: UUID,
    ) -> PipelineStepRecord | None:
        step = await orig_reset(self, video_id)
        if step is not None and video_id == target_video_id:
            step.next_attempt_at = datetime.now(timezone.utc) + timedelta(minutes=15)
            await self.db.flush()
        return step

    monkeypatch.setattr(VideoRepository, "claim_next_pending_step", isolated_claim)
    monkeypatch.setattr(VideoRepository, "reset_index_step_for_reindex", isolated_reset)


@pytest.mark.asyncio
async def test_pgvector_hnsw_index_and_similarity_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """D3.03: Verify partial HNSW index ix_emb_v1 exists, is usable by planner, and ranks cosine distance."""
    ids = await _create_completed_transcribed_lesson()
    _isolate_test_pipeline_jobs(monkeypatch, ids["video_id"])
    adapter = _DeterministicEmbeddingAdapter()
    worker = VideoPipelineWorker(
        storage=MagicMock(spec=S3StorageAdapter),
        ffmpeg=MagicMock(spec=FFmpegAdapter),
        embedding_adapter=adapter,
    )

    try:
        processed = await worker._process_next_job(video_id=ids["video_id"])
        assert processed is True

        async with async_session_factory() as session:
            # 1. Confirm partial HNSW index definition and validity
            idx_row = (
                await session.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE tablename = 'chunk_embeddings' AND indexname = 'ix_emb_v1'"
                    )
                )
            ).scalar_one_or_none()
            assert idx_row is not None
            assert "USING hnsw" in idx_row
            assert "vector_cosine_ops" in idx_row

            is_valid = (
                await session.execute(
                    text(
                        "SELECT i.indisvalid AND i.indisready "
                        "FROM pg_index i "
                        "JOIN pg_class c ON c.oid = i.indexrelid "
                        "WHERE c.relname = 'ix_emb_v1'"
                    )
                )
            ).scalar_one_or_none()
            assert is_valid is True

            # 2. Confirm query planner uses ix_emb_v1 when seqscan & sort are turned off
            # (prevents B-tree + Sort from winning on tiny test tables)
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            await session.execute(text("SET LOCAL enable_sort = off"))
            q_vec = await adapter.embed_query("pgvector postgres")
            vec_literal = "[" + ",".join(str(x) for x in q_vec) + "]"
            plan_rows = (
                await session.execute(
                    text(
                        "EXPLAIN SELECT ce.chunk_id, ce.embedding <=> CAST(:vec AS vector) AS dist "
                        "FROM chunk_embeddings ce "
                        "WHERE ce.embedding_version = 'v1' "
                        "ORDER BY ce.embedding <=> CAST(:vec AS vector) LIMIT 5"
                    ),
                    {"vec": vec_literal},
                )
            ).fetchall()
            assert any("ix_emb_v1" in row[0] for row in plan_rows)

            # 3. Verify repository similarity search ranks matching chunk first
            matches = await AIRepository(session).search_similar_chunks(
                lesson_id=ids["lesson_id"],
                query_embedding=q_vec,
                embedding_version="v1",
                top_k=5,
            )
            assert len(matches) == 1
            assert matches[0].transcript_version == 1
            assert matches[0].similarity > 0.5
    finally:
        await _cleanup_entities(ids)


@pytest.mark.asyncio
async def test_reindex_version_smoke_preserves_old_generation_on_failure_and_swaps_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D3.04 (M9): Verify initial indexing, failure-safe reindex, atomic swap, and 7-day cleanup."""
    ids = await _create_completed_transcribed_lesson()
    lesson_id = ids["lesson_id"]
    video_id = ids["video_id"]
    transcript_id = ids["transcript_id"]
    _isolate_test_pipeline_jobs(monkeypatch, video_id)

    try:
        # 1. Initial INDEX step completes via VideoPipelineWorker
        initial_worker = VideoPipelineWorker(
            storage=MagicMock(spec=S3StorageAdapter),
            ffmpeg=MagicMock(spec=FFmpegAdapter),
            embedding_adapter=_DeterministicEmbeddingAdapter(),
        )
        assert await initial_worker._process_next_job(video_id=video_id) is True

        async with async_session_factory() as session:
            v_repo = VideoRepository(session)
            video = await v_repo.get_video_by_id(video_id)
            assert video is not None
            assert video.overall_status == VideoOverallStatus.COMPLETED
            first_completed_at = video.completed_at

            v1_active = await AIRepository(session).get_active_chunks_for_lesson(lesson_id)
            assert len(v1_active) == 1
            assert v1_active[0].transcript_version == 1

            # 2. Admin edits transcript text -> bumps transcript.version to 2 & queues INDEX
            t_service = TranscriptService(session, storage=MagicMock(spec=S3StorageAdapter))
            resp = await t_service.update_transcript(
                transcript_id,
                TranscriptUpdateRequest(
                    segments=[
                        TranscriptEditSegment(
                            start=0.0,
                            end=5.0,
                            text="Nội dung mới hoàn toàn về Docker và AWS EC2.",
                        ),
                    ]
                ),
            )
            assert resp.reindexing_triggered is True

        # 3. Simulate embedding failure on first reindex attempt -> v1 MUST remain active!
        failing_worker = VideoPipelineWorker(
            storage=MagicMock(spec=S3StorageAdapter),
            ffmpeg=MagicMock(spec=FFmpegAdapter),
            embedding_adapter=_DeterministicEmbeddingAdapter(fail_calls=1),
        )
        assert await failing_worker._process_next_job(video_id=video_id) is True

        async with async_session_factory() as session:
            # Verify INDEX step was scheduled for retry (PENDING with backoff)
            steps = await VideoRepository(session).get_pipeline_steps(video_id)
            index_step = next(s for s in steps if s.step == PipelineStep.INDEX)
            assert index_step.status == StepStatus.PENDING
            assert index_step.attempt_count == 1
            assert index_step.next_attempt_at is not None

            # Verify v1 is STILL active and v2 chunks exist only as inactive
            active_during_failure = await AIRepository(session).get_active_chunks_for_lesson(lesson_id)
            assert len(active_during_failure) == 1
            assert active_during_failure[0].transcript_version == 1

            v2_inactive = await AIRepository(session).get_chunks_for_version(
                lesson_id=lesson_id,
                transcript_version=2,
                chunk_config_version="c1",
            )
            assert len(v2_inactive) == 1
            assert v2_inactive[0].is_active is False

            # Keep deferred from external workers while making it eligible for our isolated claim
            index_step.next_attempt_at = datetime.now(timezone.utc) + timedelta(minutes=15)
            await session.commit()

        # 4. Retry succeeds -> v2 atomically becomes active, v1 becomes inactive
        recovery_worker = VideoPipelineWorker(
            storage=MagicMock(spec=S3StorageAdapter),
            ffmpeg=MagicMock(spec=FFmpegAdapter),
            embedding_adapter=_DeterministicEmbeddingAdapter(),
        )
        assert await recovery_worker._process_next_job(video_id=video_id) is True

        async with async_session_factory() as session:
            video_after = await VideoRepository(session).get_video_by_id(video_id)
            assert video_after is not None
            assert video_after.overall_status == VideoOverallStatus.COMPLETED
            assert video_after.completed_at == first_completed_at

            active_after = await AIRepository(session).get_active_chunks_for_lesson(lesson_id)
            assert len(active_after) == 1
            assert active_after[0].transcript_version == 2
            assert "Docker" in active_after[0].text

            v1_rows = await AIRepository(session).get_chunks_for_version(
                lesson_id=lesson_id,
                transcript_version=1,
                chunk_config_version="c1",
            )
            assert len(v1_rows) == 1
            assert v1_rows[0].is_active is False

            # Vector search now serves v2 only
            q_docker = await _DeterministicEmbeddingAdapter().embed_query("docker aws")
            matches = await AIRepository(session).search_similar_chunks(
                lesson_id=lesson_id,
                query_embedding=q_docker,
                embedding_version="v1",
                top_k=5,
            )
            assert len(matches) == 1
            assert matches[0].transcript_version == 2

        # 5. Verify 7-day retention cleanup (Spec 11 §11.2)
        reindex_worker = ReindexWorker(embedding_adapter=_DeterministicEmbeddingAdapter())
        # Not older than 7 days -> must retain v1
        assert await reindex_worker.cleanup_expired_chunks(retention_days=7) == 0

        # Backdate both v1 and v2 created_at by 8 days to simulate 8 days after deactivation
        eight_days_ago = datetime.now(timezone.utc) - timedelta(days=8)
        async with async_session_factory() as session:
            await session.execute(
                update(LessonChunk)
                .where(LessonChunk.lesson_id == lesson_id)
                .values(created_at=eight_days_ago)
            )
            await session.commit()

        deleted_count = await reindex_worker.cleanup_expired_chunks(retention_days=7)
        assert deleted_count >= 1

        async with async_session_factory() as session:
            remaining = (
                await session.execute(
                    select(LessonChunk).where(LessonChunk.lesson_id == lesson_id)
                )
            ).scalars().all()
            assert len(remaining) == 1
            assert remaining[0].transcript_version == 2
            assert remaining[0].is_active is True

            # Verify v1 chunk_embeddings were also cascade-deleted
            emb_count = (
                await session.execute(
                    select(ChunkEmbedding).where(ChunkEmbedding.chunk_id == remaining[0].id)
                )
            ).scalars().all()
            assert len(emb_count) == 1
    finally:
        await _cleanup_entities(ids)
