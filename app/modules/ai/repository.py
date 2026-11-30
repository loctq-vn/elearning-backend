"""AI knowledge base repository: chunks, embeddings, vector retrieval, and retention (Spec 09 §3.3, §7, Spec 11 §6–7, §11.2)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models.schema import ChunkEmbedding, LessonChunk, SystemSetting
from app.modules.ai.chunker import (
    DEFAULT_CHUNK_CONFIG_VERSION,
    DEFAULT_CHUNK_OVERLAP_TOKENS,
    DEFAULT_CHUNK_SIZE_TOKENS,
    ChunkCandidate,
    ChunkConfig,
)

DEFAULT_EMBEDDING_VERSION = "v1"


@dataclass(frozen=True, slots=True)
class AIRuntimeConfig:
    """Operational AI chunking and embedding settings loaded from ``system_settings``."""

    chunk_size_tokens: int
    chunk_overlap_tokens: int
    chunk_config_version: str
    embedding_active_version: str
    embedding_dim: int
    embedding_model: str
    max_embedding_input_tokens: int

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


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value)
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
        """Load chunking and embedding settings from ``system_settings`` with spec defaults."""
        keys = (
            "chunk_size_tokens",
            "chunk_overlap_tokens",
            "chunk_config_version",
            "embedding_active_version",
            "embedding_dim",
        )
        stmt = select(SystemSetting).where(SystemSetting.key.in_(keys))
        rows = (await self.db.execute(stmt)).scalars().all()
        values = {row.key: row.value for row in rows}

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
