"""AI knowledge base repository: chunks, embeddings, vector retrieval, and retention (Spec 09 §3.3, §7, Spec 11 §6–7, §11.2)."""

from __future__ import annotations

import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.ai.prompts import ChatHistoryTurn
from app.core.config import settings
from app.db.models.schema import (
    AIFeedback,
    AIQALog,
    AISummary,
    AISummaryLog,
    Chapter,
    ChunkEmbedding,
    Course,
    CourseStatus,
    Enrollment,
    Lesson,
    LessonChunk,
    SummaryScope,
    SystemSetting,
    Transcript,
    TranscriptSegment,
    Video,
    VideoOverallStatus,
)
from app.modules.ai.chunker import (
    DEFAULT_CHUNK_CONFIG_VERSION,
    DEFAULT_CHUNK_OVERLAP_TOKENS,
    DEFAULT_CHUNK_SIZE_TOKENS,
    ChunkCandidate,
    ChunkConfig,
)

DEFAULT_EMBEDDING_VERSION = "v1"
DEFAULT_RETRIEVAL_TOP_K = 5
DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD = 0.72
DEFAULT_RETRIEVAL_TIME_WINDOW_SECONDS = 120
DEFAULT_RETRIEVAL_TIME_WEIGHT = 0.05
DEFAULT_AI_QA_DAILY_LIMIT = 50
DEFAULT_AI_SUMMARY_DAILY_LIMIT = 10


@dataclass(frozen=True, slots=True)
class AIRuntimeConfig:
    """Operational AI chunking, embedding, retrieval, and LLM settings from ``system_settings``."""

    chunk_size_tokens: int
    chunk_overlap_tokens: int
    chunk_config_version: str
    embedding_active_version: str
    embedding_dim: int
    embedding_model: str
    max_embedding_input_tokens: int
    retrieval_top_k: int = DEFAULT_RETRIEVAL_TOP_K
    retrieval_similarity_threshold: float = DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD
    retrieval_time_window_seconds: int = DEFAULT_RETRIEVAL_TIME_WINDOW_SECONDS
    retrieval_time_weight: float = DEFAULT_RETRIEVAL_TIME_WEIGHT
    ai_qa_daily_limit: int = DEFAULT_AI_QA_DAILY_LIMIT
    ai_summary_daily_limit: int = DEFAULT_AI_SUMMARY_DAILY_LIMIT
    llm_primary_model: str = settings.ai_primary_model
    llm_fallback_model: str = settings.ai_fallback_model

    def to_chunk_config(self) -> ChunkConfig:
        """Build a ``ChunkConfig`` from the runtime settings."""
        return ChunkConfig(
            chunk_size_tokens=self.chunk_size_tokens,
            chunk_overlap_tokens=self.chunk_overlap_tokens,
            chunk_config_version=self.chunk_config_version,
            max_embedding_input_tokens=self.max_embedding_input_tokens,
        )


@dataclass(frozen=True, slots=True)
class ChunkEmbeddingInput:
    """Embedding payload paired with its target ``lesson_chunks.id``."""

    chunk_id: UUID
    embedding: list[float]
    embedding_model: str
    embedding_version: str
    embedding_dim: int


@dataclass(frozen=True, slots=True)
class VectorSearchMatch:
    """Candidate chunk returned from pgvector cosine similarity search."""

    chunk_id: UUID
    chunk_index: int
    text: str
    start_time: float | None
    end_time: float | None
    transcript_version: int
    chunk_config_version: str
    cosine_distance: float
    similarity: float


@dataclass(frozen=True, slots=True)
class LessonQAContext:
    """Lesson ownership, course publish status, enrollment, and video readiness context."""

    lesson_id: UUID
    course_id: UUID
    chapter_id: UUID
    course_status: CourseStatus
    lesson_title: str
    is_trial_allowed: bool
    is_enrolled: bool
    video_overall_status: VideoOverallStatus | None
    video_duration_seconds: float | None = None


def _resolve_timezone(tz_name: str) -> timezone | ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name in {"Asia/Ho_Chi_Minh", "Asia/Saigon"}:
            return timezone(timedelta(hours=7), name=tz_name)
        raise


def local_day_bounds_utc(
    *,
    now: datetime | None = None,
    tz_name: str = settings.app_timezone,
) -> tuple[datetime, datetime, datetime]:
    """Return ``(day_start_utc, day_end_utc, next_midnight_local)`` in the business timezone."""
    tz = _resolve_timezone(tz_name)
    reference = now if now is not None else datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    local_now = reference.astimezone(tz)
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    local_end = local_start + timedelta(days=1)
    return (
        local_start.astimezone(timezone.utc),
        local_end.astimezone(timezone.utc),
        local_end,
    )


def _coerce_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_str(value: Any, default: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


class AIRepository:
    """Data access layer for ``lesson_chunks``, ``chunk_embeddings``, and AI settings."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_runtime_config(self) -> AIRuntimeConfig:
        """Load chunking, embedding, and retrieval settings from ``system_settings``."""
        keys = (
            "chunk_size_tokens",
            "chunk_overlap_tokens",
            "chunk_config_version",
            "embedding_active_version",
            "embedding_dim",
            "retrieval_top_k",
            "retrieval_similarity_threshold",
            "retrieval_time_window_seconds",
            "retrieval_time_weight",
            "ai_qa_daily_limit",
            "ai_summary_daily_limit",
            "llm_primary_model",
            "llm_fallback_model",
        )
        stmt = select(SystemSetting).where(SystemSetting.key.in_(keys))
        rows = (await self.db.execute(stmt)).scalars().all()
        values = {row.key: row.value for row in rows}

        raw_threshold = _coerce_float(
            values.get("retrieval_similarity_threshold"),
            DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
        )
        return AIRuntimeConfig(
            chunk_size_tokens=max(
                1,
                _coerce_int(values.get("chunk_size_tokens"), DEFAULT_CHUNK_SIZE_TOKENS),
            ),
            chunk_overlap_tokens=max(
                0,
                _coerce_int(values.get("chunk_overlap_tokens"), DEFAULT_CHUNK_OVERLAP_TOKENS),
            ),
            chunk_config_version=_coerce_str(
                values.get("chunk_config_version"), DEFAULT_CHUNK_CONFIG_VERSION
            ),
            embedding_active_version=_coerce_str(
                values.get("embedding_active_version"), DEFAULT_EMBEDDING_VERSION
            ),
            embedding_dim=max(
                1,
                _coerce_int(values.get("embedding_dim"), settings.embedding_dim),
            ),
            embedding_model=settings.embedding_model,
            max_embedding_input_tokens=settings.embedding_max_input_tokens,
            retrieval_top_k=max(
                1,
                _coerce_int(values.get("retrieval_top_k"), DEFAULT_RETRIEVAL_TOP_K),
            ),
            retrieval_similarity_threshold=min(1.0, max(0.0, raw_threshold)),
            retrieval_time_window_seconds=max(
                1,
                _coerce_int(
                    values.get("retrieval_time_window_seconds"),
                    DEFAULT_RETRIEVAL_TIME_WINDOW_SECONDS,
                ),
            ),
            retrieval_time_weight=max(
                0.0,
                _coerce_float(
                    values.get("retrieval_time_weight"),
                    DEFAULT_RETRIEVAL_TIME_WEIGHT,
                ),
            ),
            ai_qa_daily_limit=max(
                1,
                _coerce_int(values.get("ai_qa_daily_limit"), DEFAULT_AI_QA_DAILY_LIMIT),
            ),
            ai_summary_daily_limit=max(
                1,
                _coerce_int(
                    values.get("ai_summary_daily_limit"), DEFAULT_AI_SUMMARY_DAILY_LIMIT
                ),
            ),
            llm_primary_model=_coerce_str(
                values.get("llm_primary_model"), settings.ai_primary_model
            ),
            llm_fallback_model=_coerce_str(
                values.get("llm_fallback_model"), settings.ai_fallback_model
            ),
        )

    async def get_chunks_for_version(
        self,
        *,
        lesson_id: UUID,
        transcript_version: int,
        chunk_config_version: str,
    ) -> list[LessonChunk]:
        """Fetch ordered chunks for a specific lesson and version tuple."""
        stmt = (
            select(LessonChunk)
            .where(
                LessonChunk.lesson_id == lesson_id,
                LessonChunk.transcript_version == transcript_version,
                LessonChunk.chunk_config_version == chunk_config_version,
            )
            .order_by(LessonChunk.chunk_index.asc())
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def get_active_chunks_for_lesson(self, lesson_id: UUID) -> list[LessonChunk]:
        """Fetch currently active chunks for a lesson."""
        stmt = (
            select(LessonChunk)
            .where(
                LessonChunk.lesson_id == lesson_id,
                LessonChunk.is_active.is_(True),
            )
            .order_by(LessonChunk.chunk_index.asc())
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def upsert_lesson_chunks(
        self,
        *,
        lesson_id: UUID,
        transcript_id: UUID,
        transcript_version: int,
        chunk_config_version: str,
        chunks: Sequence[ChunkCandidate],
        initial_is_active: bool = False,
    ) -> list[LessonChunk]:
        """Idempotently persist versioned chunks without deactivating existing active chunks."""
        now = datetime.now(timezone.utc)
        if not chunks:
            await self.db.execute(
                delete(LessonChunk).where(
                    LessonChunk.lesson_id == lesson_id,
                    LessonChunk.transcript_version == transcript_version,
                    LessonChunk.chunk_config_version == chunk_config_version,
                    LessonChunk.is_active.is_(False),
                )
            )
            await self.db.flush()
            return []

        payload = [
            {
                "id": uuid4(),
                "lesson_id": lesson_id,
                "transcript_id": transcript_id,
                "transcript_version": transcript_version,
                "chunk_index": chunk.chunk_index,
                "text": chunk.text,
                "start_time": chunk.start_time,
                "end_time": chunk.end_time,
                "chunk_config_version": chunk_config_version,
                "is_active": initial_is_active,
                "created_at": now,
            }
            for chunk in chunks
        ]

        insert_stmt = pg_insert(LessonChunk).values(payload)
        # Preserve existing is_active flag on conflict so retries never deactivate live chunks.
        upsert_stmt = insert_stmt.on_conflict_do_update(
            constraint="uq_lesson_chunks_versioned_index",
            set_={
                "transcript_id": insert_stmt.excluded.transcript_id,
                "text": insert_stmt.excluded.text,
                "start_time": insert_stmt.excluded.start_time,
                "end_time": insert_stmt.excluded.end_time,
            },
        )
        await self.db.execute(upsert_stmt)

        # Clean up any leftover inactive chunks from an earlier aborted run with more chunks.
        await self.db.execute(
            delete(LessonChunk).where(
                LessonChunk.lesson_id == lesson_id,
                LessonChunk.transcript_version == transcript_version,
                LessonChunk.chunk_config_version == chunk_config_version,
                LessonChunk.chunk_index >= len(chunks),
                LessonChunk.is_active.is_(False),
            )
        )
        await self.db.flush()

        return await self.get_chunks_for_version(
            lesson_id=lesson_id,
            transcript_version=transcript_version,
            chunk_config_version=chunk_config_version,
        )

    async def get_embedded_chunk_ids(
        self,
        chunk_ids: Sequence[UUID],
        embedding_version: str,
    ) -> set[UUID]:
        """Return subset of ``chunk_ids`` that already have embeddings for ``embedding_version``."""
        if not chunk_ids:
            return set()
        stmt = select(ChunkEmbedding.chunk_id).where(
            ChunkEmbedding.chunk_id.in_(list(chunk_ids)),
            ChunkEmbedding.embedding_version == embedding_version,
        )
        return set((await self.db.execute(stmt)).scalars().all())

    async def upsert_chunk_embeddings(
        self,
        items: Sequence[ChunkEmbeddingInput],
    ) -> int:
        """Idempotently store embedding vectors keyed by ``(chunk_id, embedding_version)``."""
        if not items:
            return 0
        now = datetime.now(timezone.utc)
        payload = [
            {
                "id": uuid4(),
                "chunk_id": item.chunk_id,
                "embedding": item.embedding,
                "embedding_model": item.embedding_model,
                "embedding_version": item.embedding_version,
                "embedding_dim": item.embedding_dim,
                "created_at": now,
            }
            for item in items
        ]

        insert_stmt = pg_insert(ChunkEmbedding).values(payload)
        upsert_stmt = insert_stmt.on_conflict_do_update(
            constraint="uq_chunk_embeddings_chunk_version",
            set_={
                "embedding": insert_stmt.excluded.embedding,
                "embedding_model": insert_stmt.excluded.embedding_model,
                "embedding_dim": insert_stmt.excluded.embedding_dim,
            },
        )
        await self.db.execute(upsert_stmt)
        await self.db.flush()
        return len(payload)

    async def activate_chunk_version(
        self,
        *,
        lesson_id: UUID,
        transcript_version: int,
        chunk_config_version: str,
        embedding_version: str,
    ) -> int:
        """Atomically activate a new chunk generation after verifying all embeddings exist."""
        target_chunks = await self.get_chunks_for_version(
            lesson_id=lesson_id,
            transcript_version=transcript_version,
            chunk_config_version=chunk_config_version,
        )
        if not target_chunks:
            raise ValueError(
                f"Cannot activate empty chunk set for lesson={lesson_id} "
                f"transcript_version={transcript_version} config={chunk_config_version}"
            )

        target_ids = [chunk.id for chunk in target_chunks]
        embedded_ids = await self.get_embedded_chunk_ids(target_ids, embedding_version)
        missing = [cid for cid in target_ids if cid not in embedded_ids]
        if missing:
            raise ValueError(
                f"Cannot activate chunk version: {len(missing)} chunks lack "
                f"embedding_version={embedding_version}"
            )

        # Deactivate prior generations and activate the new generation in one transaction.
        await self.db.execute(
            update(LessonChunk)
            .where(
                LessonChunk.lesson_id == lesson_id,
                LessonChunk.is_active.is_(True),
                ~(
                    and_(
                        LessonChunk.transcript_version == transcript_version,
                        LessonChunk.chunk_config_version == chunk_config_version,
                    )
                ),
            )
            .values(is_active=False)
        )
        await self.db.execute(
            update(LessonChunk)
            .where(
                LessonChunk.lesson_id == lesson_id,
                LessonChunk.transcript_version == transcript_version,
                LessonChunk.chunk_config_version == chunk_config_version,
            )
            .values(is_active=True)
        )
        await self.db.flush()
        return len(target_chunks)

    async def has_active_indexed_chunks(
        self,
        *,
        lesson_id: UUID,
        embedding_version: str = DEFAULT_EMBEDDING_VERSION,
    ) -> bool:
        """Return whether ``lesson_id`` has at least one active chunk with an active vector."""
        stmt = (
            select(LessonChunk.id)
            .join(ChunkEmbedding, ChunkEmbedding.chunk_id == LessonChunk.id)
            .where(
                LessonChunk.lesson_id == lesson_id,
                LessonChunk.is_active.is_(True),
                ChunkEmbedding.embedding_version == embedding_version,
            )
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def search_similar_chunks(
        self,
        *,
        lesson_id: UUID,
        query_embedding: Sequence[float],
        embedding_version: str = DEFAULT_EMBEDDING_VERSION,
        top_k: int = 5,
    ) -> list[VectorSearchMatch]:
        """Run pgvector cosine similarity search scoped to one lesson and active version."""
        distance_expr = ChunkEmbedding.embedding.cosine_distance(list(query_embedding))
        stmt = (
            select(LessonChunk, distance_expr.label("cosine_distance"))
            .join(ChunkEmbedding, ChunkEmbedding.chunk_id == LessonChunk.id)
            .where(
                LessonChunk.lesson_id == lesson_id,
                LessonChunk.is_active.is_(True),
                ChunkEmbedding.embedding_version == embedding_version,
            )
            .order_by(distance_expr.asc())
            .limit(max(1, top_k))
        )
        rows = (await self.db.execute(stmt)).all()
        matches: list[VectorSearchMatch] = []
        for chunk, raw_distance in rows:
            dist = float(raw_distance)
            matches.append(
                VectorSearchMatch(
                    chunk_id=chunk.id,
                    chunk_index=chunk.chunk_index,
                    text=chunk.text,
                    start_time=chunk.start_time,
                    end_time=chunk.end_time,
                    transcript_version=chunk.transcript_version,
                    chunk_config_version=chunk.chunk_config_version,
                    cosine_distance=dist,
                    similarity=1.0 - dist,
                )
            )
        return matches

    async def delete_inactive_chunks_older_than(
        self,
        *,
        retention_days: int = 7,
        now: datetime | None = None,
    ) -> int:
        """Delete inactive chunks/embeddings whose deactivation age exceeds ``retention_days``.

        Since ``lesson_chunks`` tracks ``created_at`` (Spec 09 §5.4), a deactivated chunk's
        effective deactivation time is ``max(chunk.created_at, latest_active_chunk.created_at)``
        for its lesson. This guarantees old versions are kept at least ``retention_days``
        after replacement regardless of when they were originally created.
        """
        reference_now = now or datetime.now(timezone.utc)
        cutoff = reference_now - timedelta(days=retention_days)

        active_cutoff_subq = (
            select(
                LessonChunk.lesson_id.label("lesson_id"),
                func.max(LessonChunk.created_at).label("active_created_at"),
            )
            .where(LessonChunk.is_active.is_(True))
            .group_by(LessonChunk.lesson_id)
            .subquery()
        )

        eligible_ids_stmt = (
            select(LessonChunk.id)
            .outerjoin(
                active_cutoff_subq,
                LessonChunk.lesson_id == active_cutoff_subq.c.lesson_id,
            )
            .where(
                LessonChunk.is_active.is_(False),
                LessonChunk.created_at <= cutoff,
                func.coalesce(active_cutoff_subq.c.active_created_at, cutoff) <= cutoff,
            )
        )
        eligible_ids = list((await self.db.execute(eligible_ids_stmt)).scalars().all())
        if not eligible_ids:
            return 0

        res = await self.db.execute(
            delete(LessonChunk).where(LessonChunk.id.in_(eligible_ids))
        )
        await self.db.flush()
        rowcount = res.rowcount if isinstance(res, CursorResult) else None
        return int(rowcount if rowcount is not None else len(eligible_ids))

    async def get_lesson_qa_context(
        self,
        *,
        lesson_id: UUID,
        user_id: UUID,
    ) -> LessonQAContext | None:
        """Load lesson metadata, course status, video status, and enrollment flag for one user."""
        stmt = (
            select(
                Lesson.id,
                Lesson.course_id,
                Lesson.chapter_id,
                Course.status.label("course_status"),
                Lesson.title,
                Lesson.is_trial_allowed,
                Lesson.duration_seconds.label("lesson_duration_seconds"),
                Video.overall_status,
                Video.duration_seconds.label("video_duration_seconds"),
                Enrollment.id.label("enrollment_id"),
            )
            .join(Course, Course.id == Lesson.course_id)
            .outerjoin(Video, Video.lesson_id == Lesson.id)
            .outerjoin(
                Enrollment,
                and_(
                    Enrollment.course_id == Lesson.course_id,
                    Enrollment.user_id == user_id,
                ),
            )
            .where(Lesson.id == lesson_id, Course.deleted_at.is_(None))
        )
        row = (await self.db.execute(stmt)).first()
        if row is None:
            return None
        video_duration_seconds = (
            float(row.video_duration_seconds)
            if row.video_duration_seconds is not None and row.video_duration_seconds > 0
            else (
                float(row.lesson_duration_seconds)
                if row.lesson_duration_seconds is not None and row.lesson_duration_seconds > 0
                else None
            )
        )
        return LessonQAContext(
            lesson_id=row.id,
            course_id=row.course_id,
            chapter_id=row.chapter_id,
            course_status=row.course_status,
            lesson_title=row.title,
            is_trial_allowed=bool(row.is_trial_allowed),
            is_enrolled=row.enrollment_id is not None,
            video_overall_status=row.overall_status,
            video_duration_seconds=video_duration_seconds,
        )

    async def count_daily_qa_usage(
        self,
        *,
        user_id: UUID,
        day_start_utc: datetime,
        day_end_utc: datetime,
    ) -> int:
        """Count completed Q&A logs (in-scope and out-of-scope) for a user within one day."""
        stmt = select(func.count(AIQALog.id)).where(
            AIQALog.user_id == user_id,
            AIQALog.created_at >= day_start_utc,
            AIQALog.created_at < day_end_utc,
            AIQALog.answer.is_not(None),
        )
        return int((await self.db.execute(stmt)).scalar_one() or 0)

    async def get_chat_history_turns(
        self,
        *,
        user_id: UUID,
        lesson_id: UUID,
        message_ids: Sequence[UUID],
    ) -> list[ChatHistoryTurn]:
        """Load prior completed Q&A turns owned by ``user_id`` in the same lesson."""
        if not message_ids:
            return []
        stmt = (
            select(AIQALog.question, AIQALog.answer)
            .where(
                AIQALog.id.in_(list(message_ids)),
                AIQALog.user_id == user_id,
                AIQALog.lesson_id == lesson_id,
                AIQALog.answer.is_not(None),
            )
            .order_by(AIQALog.created_at.asc())
        )
        rows = (await self.db.execute(stmt)).all()
        return [
            ChatHistoryTurn(question=q, answer=a)
            for q, a in rows
            if isinstance(a, str) and a.strip()
        ]

    async def create_qa_log(
        self,
        *,
        user_id: UUID,
        lesson_id: UUID,
        question: str,
        answer: str | None,
        sources: list[dict[str, Any]] | None,
        video_position_seconds: float | None,
        response_time_ms: int | None,
        prompt_version: str | None,
        created_at: datetime | None = None,
    ) -> AIQALog:
        """Persist one AI Q&A interaction (or failed attempt with ``answer=None``)."""
        record = AIQALog(
            id=uuid4(),
            user_id=user_id,
            lesson_id=lesson_id,
            question=question,
            answer=answer,
            sources=cast(Any, sources),
            video_position_seconds=video_position_seconds,
            response_time_ms=response_time_ms,
            feedback=AIFeedback.NONE,
            prompt_version=prompt_version,
            created_at=created_at or datetime.now(timezone.utc),
        )
        self.db.add(record)
        await self.db.flush()
        return record

    async def list_chat_history_logs(
        self,
        *,
        user_id: UUID,
        lesson_id: UUID,
        offset: int = 0,
        limit: int = 25,
        order: Literal["asc", "desc"] = "desc",
    ) -> tuple[list[AIQALog], int]:
        """Fetch paginated completed Q&A logs for one user and lesson."""
        filters = (
            AIQALog.user_id == user_id,
            AIQALog.lesson_id == lesson_id,
            AIQALog.answer.is_not(None),
        )
        total_stmt = select(func.count(AIQALog.id)).where(*filters)
        total = int((await self.db.execute(total_stmt)).scalar_one() or 0)
        if total == 0 or limit <= 0:
            return [], total

        order_clauses = (
            (AIQALog.created_at.desc(), AIQALog.id.desc())
            if order == "desc"
            else (AIQALog.created_at.asc(), AIQALog.id.asc())
        )
        rows_stmt = (
            select(AIQALog)
            .where(*filters)
            .order_by(*order_clauses)
            .offset(max(0, offset))
            .limit(limit)
        )
        rows = list((await self.db.execute(rows_stmt)).scalars().all())
        return rows, total

    async def get_lesson_suggestion_texts(
        self,
        *,
        lesson_id: UUID,
        limit: int = 4,
    ) -> list[str]:
        """Load representative active chunk texts (or transcript segments) for question chips."""
        chunk_stmt = (
            select(LessonChunk.text)
            .where(LessonChunk.lesson_id == lesson_id, LessonChunk.is_active.is_(True))
            .order_by(LessonChunk.chunk_index.asc())
            .limit(max(1, limit))
        )
        chunk_texts = [t for t in (await self.db.execute(chunk_stmt)).scalars().all() if t.strip()]
        if chunk_texts:
            return chunk_texts

        segment_stmt = (
            select(TranscriptSegment.text)
            .join(Transcript, Transcript.id == TranscriptSegment.transcript_id)
            .where(Transcript.lesson_id == lesson_id)
            .order_by(TranscriptSegment.segment_index.asc())
            .limit(max(1, limit * 3))
        )
        return [t for t in (await self.db.execute(segment_stmt)).scalars().all() if t.strip()]

    async def update_qa_feedback(
        self,
        *,
        message_id: UUID,
        user_id: UUID,
        feedback: AIFeedback,
    ) -> AIQALog | None:
        """Update feedback on an owned completed AI message, or return ``None`` if absent."""
        stmt = select(AIQALog).where(
            AIQALog.id == message_id,
            AIQALog.user_id == user_id,
            AIQALog.answer.is_not(None),
        )
        record = (await self.db.execute(stmt)).scalar_one_or_none()
        if record is None:
            return None
        record.feedback = feedback
        await self.db.flush()
        return record

    async def get_chapter_in_course(
        self,
        *,
        chapter_id: UUID,
        course_id: UUID,
    ) -> Chapter | None:
        """Verify that ``chapter_id`` exists within ``course_id``."""
        stmt = select(Chapter).where(
            Chapter.id == chapter_id,
            Chapter.course_id == course_id,
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def chapter_has_non_trial_lessons(self, chapter_id: UUID) -> bool:
        """Return whether ``chapter_id`` contains any lesson requiring course enrollment."""
        stmt = (
            select(Lesson.id)
            .where(
                Lesson.chapter_id == chapter_id,
                Lesson.is_trial_allowed.is_(False),
            )
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def get_lesson_transcript_for_summary(
        self,
        lesson_id: UUID,
    ) -> tuple[int, list[TranscriptSegment]]:
        """Load transcript version and ordered segments for one lesson."""
        transcript_stmt = select(Transcript).where(Transcript.lesson_id == lesson_id)
        transcript = (await self.db.execute(transcript_stmt)).scalar_one_or_none()
        if transcript is None:
            return 1, []
        seg_stmt = (
            select(TranscriptSegment)
            .where(TranscriptSegment.transcript_id == transcript.id)
            .order_by(TranscriptSegment.segment_index.asc(), TranscriptSegment.start_time.asc())
        )
        segments = list((await self.db.execute(seg_stmt)).scalars().all())
        return transcript.version, segments

    async def get_chapter_transcript_for_summary(
        self,
        chapter_id: UUID,
    ) -> tuple[int, list[TranscriptSegment]]:
        """Load deterministic transcript version key and ordered segments across a chapter."""
        stmt = (
            select(Lesson.id, Transcript.id, Transcript.version)
            .join(Transcript, Transcript.lesson_id == Lesson.id)
            .where(Lesson.chapter_id == chapter_id)
            .order_by(Lesson.order_index.asc(), Lesson.id.asc())
        )
        rows = (await self.db.execute(stmt)).all()
        if not rows:
            return 1, []

        version_fingerprint = "|".join(f"{l_id}:{int(ver)}" for l_id, _, ver in rows)
        combined_version = max(1, zlib.crc32(version_fingerprint.encode("utf-8")) & 0x7FFFFFFF)
        transcript_order = {t_id: idx for idx, (_, t_id, _) in enumerate(rows)}
        seg_stmt = (
            select(TranscriptSegment)
            .where(TranscriptSegment.transcript_id.in_(list(transcript_order.keys())))
            .order_by(TranscriptSegment.segment_index.asc(), TranscriptSegment.start_time.asc())
        )
        segments = list((await self.db.execute(seg_stmt)).scalars().all())
        segments.sort(key=lambda s: (transcript_order[s.transcript_id], s.segment_index, s.start_time))
        return combined_version, segments

    async def count_daily_summary_usage(
        self,
        *,
        user_id: UUID,
        day_start_utc: datetime,
        day_end_utc: datetime,
    ) -> int:
        """Count non-cached AI summary generations for a user within one business day."""
        stmt = select(func.count(AISummaryLog.id)).where(
            AISummaryLog.user_id == user_id,
            AISummaryLog.created_at >= day_start_utc,
            AISummaryLog.created_at < day_end_utc,
            AISummaryLog.is_cached.is_(False),
        )
        return int((await self.db.execute(stmt)).scalar_one() or 0)

    async def create_summary_log(
        self,
        *,
        user_id: UUID,
        lesson_id: UUID,
        scope: SummaryScope,
        chapter_id: UUID | None,
        summary_id: UUID | None,
        is_cached: bool,
        model: str | None,
        response_time_ms: int | None,
        created_at: datetime | None = None,
    ) -> AISummaryLog:
        """Persist one AI summary generation audit log entry for durable quota tracking."""
        record = AISummaryLog(
            id=uuid4(),
            user_id=user_id,
            lesson_id=lesson_id,
            scope=scope,
            chapter_id=chapter_id,
            summary_id=summary_id,
            is_cached=is_cached,
            model=model,
            response_time_ms=response_time_ms,
            created_at=created_at or datetime.now(timezone.utc),
        )
        self.db.add(record)
        await self.db.flush()
        return record

    async def get_cached_summary(
        self,
        *,
        lesson_id: UUID,
        scope: SummaryScope,
        chapter_id: UUID | None,
        transcript_version: int,
    ) -> AISummary | None:
        """Fetch cached summary matching lesson, scope, optional chapter, and transcript version."""
        filters = [
            AISummary.lesson_id == lesson_id,
            AISummary.scope == scope,
            AISummary.transcript_version == transcript_version,
            AISummary.chapter_id.is_(None)
            if chapter_id is None
            else AISummary.chapter_id == chapter_id,
        ]
        stmt = (
            select(AISummary)
            .where(*filters)
            .order_by(AISummary.created_at.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalars().first()

    async def upsert_summary(
        self,
        *,
        lesson_id: UUID,
        scope: SummaryScope,
        chapter_id: UUID | None,
        content: str,
        model: str | None,
        transcript_version: int,
        created_at: datetime | None = None,
    ) -> AISummary:
        """Atomically create or update cached summary for ``(lesson_id, scope, chapter_id, transcript_version)``."""
        now = created_at or datetime.now(timezone.utc)
        insert_stmt = pg_insert(AISummary).values(
            id=uuid4(),
            lesson_id=lesson_id,
            scope=scope,
            chapter_id=chapter_id,
            content=content,
            model=model,
            transcript_version=transcript_version,
            created_at=now,
        )
        update_fields = {
            "content": insert_stmt.excluded.content,
            "model": insert_stmt.excluded.model,
            "created_at": insert_stmt.excluded.created_at,
        }
        if chapter_id is None:
            upsert_stmt = insert_stmt.on_conflict_do_update(
                index_elements=["lesson_id", "scope", "transcript_version"],
                index_where=AISummary.chapter_id.is_(None),
                set_=update_fields,
            ).returning(AISummary)
        else:
            upsert_stmt = insert_stmt.on_conflict_do_update(
                constraint="uq_ai_summaries_scope_version",
                set_=update_fields,
            ).returning(AISummary)

        row = (await self.db.execute(upsert_stmt)).scalar_one()
        await self.db.flush()
        return row
