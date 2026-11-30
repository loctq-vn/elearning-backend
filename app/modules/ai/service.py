"""AI indexing and retrieval orchestration services (Spec 10 §5.6, Spec 11 §6–7, §11.2)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.ai.embeddings import EmbeddingProvider, create_embedding_adapter
from app.db.session import async_session_factory
from app.modules.ai.chunker import chunk_transcript_segments
from app.modules.ai.repository import AIRepository, ChunkEmbeddingInput
from app.modules.transcripts.repository import TranscriptRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IndexingResult:
    """Summary returned after building and activating lesson chunks and embeddings."""

    lesson_id: UUID
    transcript_id: UUID
    transcript_version: int
    chunk_config_version: str
    embedding_version: str
    total_chunks: int
    newly_embedded_chunks: int


class AIIndexingService:
    """Coordinates transcript chunking, embedding generation, and atomic version activation."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
        embedding_adapter: EmbeddingProvider | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.embedding_adapter = embedding_adapter or create_embedding_adapter()

    async def index_lesson_transcript(self, lesson_id: UUID) -> IndexingResult:
        """Build chunks + vectors for the latest transcript version and activate atomically.

        External embedding API calls happen strictly outside open DB transactions (Spec 10 §5.6).
        Previously active chunks stay ``is_active=True`` until all new vectors are persisted.
        """
        # Phase 1: Read transcript & config, persist candidate chunks (inactive)
        async with self.session_factory() as session:
            transcript_repo = TranscriptRepository(session)
            ai_repo = AIRepository(session)

            transcript = await transcript_repo.get_by_lesson_id(lesson_id)
            if transcript is None:
                raise ValueError(f"Transcript not found for lesson {lesson_id}")

            segments = await transcript_repo.get_segments_by_transcript_id(transcript.id)
            if not segments:
                raise ValueError(f"Transcript {transcript.id} has no segments to index")

            runtime_cfg = await ai_repo.get_runtime_config()
            candidates = chunk_transcript_segments(segments, runtime_cfg.to_chunk_config())
            if not candidates:
                raise ValueError(
                    f"Transcript {transcript.id} produced no non-empty chunks for indexing"
                )

            persisted_chunks = await ai_repo.upsert_lesson_chunks(
                lesson_id=lesson_id,
                transcript_id=transcript.id,
                transcript_version=transcript.version,
                chunk_config_version=runtime_cfg.chunk_config_version,
                chunks=candidates,
                initial_is_active=False,
            )
            already_embedded = await ai_repo.get_embedded_chunk_ids(
                [chunk.id for chunk in persisted_chunks],
                runtime_cfg.embedding_active_version,
            )
            missing_chunks = [
                (chunk.id, chunk.text)
                for chunk in persisted_chunks
                if chunk.id not in already_embedded
            ]
            transcript_id = transcript.id
            transcript_version = transcript.version
            await session.commit()

        # Phase 2: Generate embeddings over network with no DB transaction held open
        new_embedding_inputs: list[ChunkEmbeddingInput] = []
        if missing_chunks:
            vectors = await self.embedding_adapter.embed_texts(
                [text for _, text in missing_chunks],
                model=runtime_cfg.embedding_model,
                dimensions=runtime_cfg.embedding_dim,
            )
            for (chunk_id, _), vector in zip(missing_chunks, vectors, strict=True):
                new_embedding_inputs.append(
                    ChunkEmbeddingInput(
                        chunk_id=chunk_id,
                        embedding=vector,
                        embedding_model=runtime_cfg.embedding_model,
                        embedding_version=runtime_cfg.embedding_active_version,
                        embedding_dim=runtime_cfg.embedding_dim,
                    )
                )

        # Phase 3: Persist new embeddings and atomically switch active chunk version
        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            if new_embedding_inputs:
                await ai_repo.upsert_chunk_embeddings(new_embedding_inputs)

            activated_count = await ai_repo.activate_chunk_version(
                lesson_id=lesson_id,
                transcript_version=transcript_version,
                chunk_config_version=runtime_cfg.chunk_config_version,
                embedding_version=runtime_cfg.embedding_active_version,
            )
            await session.commit()

        logger.info(
            "Indexed lesson=%s transcript_version=%d config=%s embedding=%s chunks=%d new_vectors=%d",
            lesson_id,
            transcript_version,
            runtime_cfg.chunk_config_version,
            runtime_cfg.embedding_active_version,
            activated_count,
            len(new_embedding_inputs),
        )
        return IndexingResult(
            lesson_id=lesson_id,
            transcript_id=transcript_id,
            transcript_version=transcript_version,
            chunk_config_version=runtime_cfg.chunk_config_version,
            embedding_version=runtime_cfg.embedding_active_version,
            total_chunks=activated_count,
            newly_embedded_chunks=len(new_embedding_inputs),
        )
