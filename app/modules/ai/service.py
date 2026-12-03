"""AI indexing, retrieval, and RAG Q&A orchestration services (Spec 08 §4.1, Spec 10 §5.6, Spec 11 §6–10)."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid5

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.adapters.ai.embeddings import (
    EmbeddingError,
    EmbeddingProvider,
    create_embedding_adapter,
)
from app.adapters.ai.llm import (
    LLMError,
    LLMProvider,
    LLMTimeoutError,
    create_llm_adapter,
)
from app.adapters.ai.prompts import (
    DEFAULT_OUT_OF_SCOPE_ANSWER,
    build_no_match_answer,
    build_rag_prompt,
    build_summary_prompt,
    count_transcript_words,
    format_timestamp_label,
    parse_rag_answer,
    parse_summary_output,
)
from app.adapters.ai.prompts.summarize import MIN_SUMMARY_TRANSCRIPT_WORDS
from app.core.errors import AppError
from app.db.models.schema import (
    AIFeedback,
    AIQALog,
    CourseStatus,
    SummaryScope,
    UserRole,
    VideoOverallStatus,
)
from app.db.session import async_session_factory
from app.modules.ai.chunker import chunk_transcript_segments
from app.modules.ai.repository import (
    AIRepository,
    ChunkEmbeddingInput,
    LessonQAContext,
    VectorSearchMatch,
    local_day_bounds_utc,
)
from app.modules.ai.schemas import (
    AIFeedbackRequest,
    AIFeedbackResponse,
    AISourceOut,
    AskAIRequest,
    AskAIResponse,
    ChatHistoryResponse,
    ChatMessageOut,
    KeyTimestampOut,
    SuggestedQuestionsResponse,
    SummarizeRequest,
    SummarizeResponse,
)
from app.modules.transcripts.repository import TranscriptRepository

logger = logging.getLogger(__name__)

_RETRIEVAL_CANDIDATE_MULTIPLIER = 20
_MIN_RETRIEVAL_CANDIDATES = 100
MIN_QUESTION_LENGTH = 5
MAX_QUESTION_LENGTH = 500
NO_MATCH_BASE_ANSWER = DEFAULT_OUT_OF_SCOPE_ANSWER

__all__ = [
    "MAX_QUESTION_LENGTH",
    "MIN_QUESTION_LENGTH",
    "NO_MATCH_BASE_ANSWER",
    "AIIndexingService",
    "AIQAService",
    "AIRetrievalService",
    "AISummaryService",
    "IndexingResult",
    "RankedChunkMatch",
    "RetrievalResult",
    "build_no_match_answer",
    "compute_effective_distance",
    "format_timestamp_label",
    "rank_and_filter_candidates",
]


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


@dataclass(frozen=True, slots=True)
class RankedChunkMatch:
    """Candidate chunk enriched with effective temporal-weighted cosine distance."""

    chunk_id: UUID
    chunk_index: int
    text: str
    start_time: float | None
    end_time: float | None
    transcript_version: int
    chunk_config_version: str
    cosine_distance: float
    effective_distance: float
    similarity: float

    def to_source(self) -> AISourceOut:
        """Convert match into API citation payload matching Spec 08 §4.1."""
        return AISourceOut(
            chunk_id=self.chunk_id,
            text=self.text,
            start_time=max(0.0, float(self.start_time or 0.0)),
            end_time=max(0.0, float(self.end_time or 0.0)),
            relevance_score=max(0.0, min(1.0, round(self.similarity, 4))),
        )


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """Outcome of lesson-scoped semantic retrieval (Spec 11 §8.1–8.3)."""

    lesson_id: UUID
    embedding_version: str
    matches: list[RankedChunkMatch]
    sources: list[AISourceOut]
    is_out_of_scope: bool
    no_match_answer: str | None = None


def compute_effective_distance(
    *,
    cosine_distance: float,
    chunk_start_time: float | None,
    video_position_seconds: float | None,
    time_window_seconds: int,
    time_weight: float,
) -> float:
    """Compute effective distance ``d' = d - w * max(0, 1 - |s - t| / W)`` (Spec 11 §8.2)."""
    if (
        video_position_seconds is None
        or video_position_seconds < 0
        or chunk_start_time is None
        or time_window_seconds <= 0
        or time_weight <= 0.0
    ):
        return cosine_distance
    proximity = max(0.0, 1.0 - abs(chunk_start_time - video_position_seconds) / time_window_seconds)
    return cosine_distance - time_weight * proximity


def rank_and_filter_candidates(
    candidates: Sequence[VectorSearchMatch],
    *,
    video_position_seconds: float | None,
    top_k: int,
    similarity_threshold: float,
    time_window_seconds: int,
    time_weight: float,
) -> list[RankedChunkMatch]:
    """Rank candidates by ``d'``, slice Top-K, then enforce threshold on raw similarity ``1 - d``."""
    scored = [
        RankedChunkMatch(
            chunk_id=c.chunk_id,
            chunk_index=c.chunk_index,
            text=c.text,
            start_time=c.start_time,
            end_time=c.end_time,
            transcript_version=c.transcript_version,
            chunk_config_version=c.chunk_config_version,
            cosine_distance=c.cosine_distance,
            effective_distance=compute_effective_distance(
                cosine_distance=c.cosine_distance,
                chunk_start_time=c.start_time,
                video_position_seconds=video_position_seconds,
                time_window_seconds=time_window_seconds,
                time_weight=time_weight,
            ),
            similarity=c.similarity,
        )
        for c in candidates
    ]
    # Rank by effective distance ascending, then raw cosine distance and chunk index for stability.
    scored.sort(key=lambda m: (m.effective_distance, m.cosine_distance, m.chunk_index))
    top_candidates = scored[: max(1, top_k)]
    # Spec 11 §8.2: Threshold applies strictly on raw cosine similarity (1 - d), never on d'.
    return [match for match in top_candidates if match.similarity >= similarity_threshold]


class AIRetrievalService:
    """Coordinates question embedding, lesson-scoped retrieval, ranking, and no-match handling."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
        embedding_adapter: EmbeddingProvider | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.embedding_adapter = embedding_adapter or create_embedding_adapter()

    async def retrieve_for_question(
        self,
        *,
        lesson_id: UUID,
        question: str,
        video_position_seconds: float | None = None,
    ) -> RetrievalResult:
        """Embed ``question`` outside DB transactions and retrieve qualifying lesson chunks."""
        cleaned_question = question.strip()
        if not cleaned_question:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Câu hỏi không được để trống.",
            )

        # Phase 1: Read active retrieval config and verify lesson has active indexed chunks.
        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            runtime_cfg = await ai_repo.get_runtime_config()
            has_chunks = await ai_repo.has_active_indexed_chunks(
                lesson_id=lesson_id,
                embedding_version=runtime_cfg.embedding_active_version,
            )

        if not has_chunks:
            logger.info(
                "Retrieval no-match (no active chunks): lesson=%s version=%s",
                lesson_id,
                runtime_cfg.embedding_active_version,
            )
            return RetrievalResult(
                lesson_id=lesson_id,
                embedding_version=runtime_cfg.embedding_active_version,
                matches=[],
                sources=[],
                is_out_of_scope=True,
                no_match_answer=build_no_match_answer(video_position_seconds),
            )

        # Phase 2: Generate query embedding over network with no DB transaction held open.
        try:
            query_vector = await self.embedding_adapter.embed_query(
                cleaned_question,
                model=runtime_cfg.embedding_model,
                dimensions=runtime_cfg.embedding_dim,
            )
        except EmbeddingError as exc:
            is_timeout = "timed out" in str(exc).lower()
            raise AppError(
                status_code=504 if is_timeout else 502,
                code="GATEWAY_TIMEOUT" if is_timeout else "BAD_GATEWAY",
                message=(
                    "Dịch vụ AI phản hồi quá chậm, vui lòng thử lại."
                    if is_timeout
                    else "Dịch vụ nhúng AI tạm thời không khả dụng, vui lòng thử lại."
                ),
            ) from exc

        # Phase 3: Fetch candidate chunks scoped to this lesson and active embedding version.
        candidate_limit = max(
            runtime_cfg.retrieval_top_k * _RETRIEVAL_CANDIDATE_MULTIPLIER,
            _MIN_RETRIEVAL_CANDIDATES,
        )
        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            candidates = await ai_repo.search_similar_chunks(
                lesson_id=lesson_id,
                query_embedding=query_vector,
                embedding_version=runtime_cfg.embedding_active_version,
                top_k=candidate_limit,
            )

        # Phase 4: Apply temporal weighting, Top-K truncation, and raw similarity threshold.
        ranked = rank_and_filter_candidates(
            candidates,
            video_position_seconds=video_position_seconds,
            top_k=runtime_cfg.retrieval_top_k,
            similarity_threshold=runtime_cfg.retrieval_similarity_threshold,
            time_window_seconds=runtime_cfg.retrieval_time_window_seconds,
            time_weight=runtime_cfg.retrieval_time_weight,
        )

        if not ranked:
            logger.info(
                "Retrieval no-match (below threshold %.2f): lesson=%s candidates=%d",
                runtime_cfg.retrieval_similarity_threshold,
                lesson_id,
                len(candidates),
            )
            return RetrievalResult(
                lesson_id=lesson_id,
                embedding_version=runtime_cfg.embedding_active_version,
                matches=[],
                sources=[],
                is_out_of_scope=True,
                no_match_answer=build_no_match_answer(video_position_seconds),
            )

        sources = [match.to_source() for match in ranked]
        logger.info(
            "Retrieval matched lesson=%s version=%s candidates=%d kept=%d top_sim=%.4f",
            lesson_id,
            runtime_cfg.embedding_active_version,
            len(candidates),
            len(ranked),
            ranked[0].similarity,
        )
        return RetrievalResult(
            lesson_id=lesson_id,
            embedding_version=runtime_cfg.embedding_active_version,
            matches=ranked,
            sources=sources,
            is_out_of_scope=False,
            no_match_answer=None,
        )


def _validate_question_text(question: str) -> str:
    cleaned = question.strip()
    if len(cleaned) < MIN_QUESTION_LENGTH:
        raise AppError(
            status_code=400,
            code="QUESTION_TOO_SHORT",
            message=f"Câu hỏi phải có ít nhất {MIN_QUESTION_LENGTH} ký tự.",
        )
    if len(cleaned) > MAX_QUESTION_LENGTH:
        raise AppError(
            status_code=400,
            code="VALIDATION_ERROR",
            message=f"Câu hỏi không được vượt quá {MAX_QUESTION_LENGTH} ký tự.",
            details={"question": [f"Maximum length is {MAX_QUESTION_LENGTH} characters"]},
        )
    return cleaned


def _validate_lesson_enrollment_access(
    ctx: LessonQAContext | None,
    *,
    user_role: UserRole,
) -> LessonQAContext:
    """Verify lesson exists, its course is published (for students), and caller has access."""
    is_admin = user_role == UserRole.ADMIN
    if ctx is None or (ctx.course_status != CourseStatus.PUBLISHED and not is_admin):
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message="Không tìm thấy bài giảng yêu cầu.",
        )
    if not (is_admin or ctx.is_trial_allowed or ctx.is_enrolled):
        raise AppError(
            status_code=403,
            code="NOT_ENROLLED",
            message="Vui lòng mua khóa học để sử dụng trợ giảng AI.",
        )
    return ctx


def _validate_lesson_access(
    ctx: LessonQAContext | None,
    *,
    user_role: UserRole,
) -> LessonQAContext:
    """Verify enrollment/trial access and that the lesson video finished processing."""
    verified = _validate_lesson_enrollment_access(ctx, user_role=user_role)
    if verified.video_overall_status != VideoOverallStatus.COMPLETED:
        raise AppError(
            status_code=422,
            code="VIDEO_NOT_READY",
            message="Video bài giảng chưa xử lý xong, vui lòng thử lại sau.",
        )
    return verified


_LESSON_PREFIX_RE = re.compile(
    r"^\s*(?:bài(?:\s+học)?|lesson|chương|module|phần)\s*\d+\s*[:.\-–]\s*",
    flags=re.IGNORECASE,
)


def _extract_lesson_topic(lesson_title: str) -> str:
    cleaned = _LESSON_PREFIX_RE.sub("", lesson_title).strip()
    return cleaned or lesson_title.strip()


def _extract_snippet_focus(snippet_texts: Sequence[str]) -> str | None:
    """Pull a short phrase from early transcript chunks to personalize one suggested question."""
    for raw in snippet_texts:
        normalized = " ".join(raw.split())
        if not normalized:
            continue
        first_sentence = re.split(r"[.!?]\s+", normalized, maxsplit=1)[0].strip(" ,.;:-")
        if 12 <= len(first_sentence) <= 80:
            return first_sentence
    return None


def _build_suggested_questions(lesson_title: str, snippet_texts: Sequence[str]) -> list[str]:
    """Generate 4 concise, lesson-scoped starter questions for the AI Tutor chat UI."""
    topic = _extract_lesson_topic(lesson_title)
    focus = _extract_snippet_focus(snippet_texts)
    suggestions = [
        f"Tóm tắt các ý chính của bài \"{topic}\" là gì?",
        f"Khái niệm quan trọng nhất trong bài \"{topic}\" được giải thích như thế nào?",
        (
            f"Trong bài có nhắc tới \"{focus}\", phần này hoạt động ra sao?"
            if focus
            else f"Có ví dụ minh họa nào giúp hiểu rõ hơn về {topic} trong bài giảng?"
        ),
        f"Những lỗi thường gặp hoặc điểm cần lưu ý khi áp dụng {topic} là gì?",
    ]
    return suggestions[:4]


def _parse_stored_sources(raw_sources: object) -> list[AISourceOut]:
    if not isinstance(raw_sources, list):
        return []
    parsed: list[AISourceOut] = []
    for item in raw_sources:
        if not isinstance(item, dict):
            continue
        try:
            parsed.append(AISourceOut.model_validate(item))
        except ValidationError:
            continue
    return parsed


def _expand_qa_log_messages(
    log: AIQALog,
    *,
    order: Literal["asc", "desc"] = "desc",
) -> list[ChatMessageOut]:
    """Convert one completed ``AIQALog`` row into user + ai ``ChatMessageOut`` items."""
    user_msg = ChatMessageOut(
        id=uuid5(log.id, "user"),
        role="user",
        content=log.question,
        sources=None,
        is_out_of_scope=None,
        created_at=log.created_at,
    )
    if log.answer is None:
        return [user_msg]

    sources = _parse_stored_sources(log.sources)
    ai_msg = ChatMessageOut(
        id=log.id,
        role="ai",
        content=log.answer,
        sources=sources,
        is_out_of_scope=(len(sources) == 0),
        created_at=log.created_at,
    )
    return [ai_msg, user_msg] if order == "desc" else [user_msg, ai_msg]


def _raise_quota_exceeded(*, daily_limit: int, reset_at: datetime) -> None:
    raise AppError(
        status_code=429,
        code="AI_QUOTA_EXCEEDED",
        message="Bạn đã sử dụng hết lượt hỏi AI hôm nay.",
        details={
            "questions_remaining": 0,
            "daily_limit": daily_limit,
            "reset_at": reset_at.isoformat(),
        },
        headers={
            "X-AI-Questions-Remaining": "0",
            "X-AI-Daily-Limit": str(daily_limit),
        },
    )


class AIQAService:
    """Orchestrates scope checks, daily quota, RAG retrieval, LLM generation, and QA logging."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
        retrieval_service: AIRetrievalService | None = None,
        embedding_adapter: EmbeddingProvider | None = None,
        llm_adapter: LLMProvider | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.retrieval_service = retrieval_service or AIRetrievalService(
            session_factory=session_factory,
            embedding_adapter=embedding_adapter,
        )
        self.llm_adapter = llm_adapter or create_llm_adapter()

    async def ask_question(
        self,
        *,
        user_id: UUID,
        user_role: UserRole = UserRole.STUDENT,
        lesson_id: UUID,
        payload: AskAIRequest,
        now: datetime | None = None,
    ) -> AskAIResponse:
        """Execute lesson-scoped RAG Q&A without holding a DB transaction during AI calls."""
        started_at = time.monotonic()
        cleaned_question = _validate_question_text(payload.question)
        day_start_utc, day_end_utc, next_midnight_local = local_day_bounds_utc(now=now)

        # Phase 1: Short DB read for access control, daily quota, runtime config, and history.
        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            runtime_cfg = await ai_repo.get_runtime_config()
            lesson_ctx = _validate_lesson_access(
                await ai_repo.get_lesson_qa_context(lesson_id=lesson_id, user_id=user_id),
                user_role=user_role,
            )
            used_today = await ai_repo.count_daily_qa_usage(
                user_id=user_id,
                day_start_utc=day_start_utc,
                day_end_utc=day_end_utc,
            )
            if used_today >= runtime_cfg.ai_qa_daily_limit:
                _raise_quota_exceeded(
                    daily_limit=runtime_cfg.ai_qa_daily_limit,
                    reset_at=next_midnight_local,
                )

            chat_history = await ai_repo.get_chat_history_turns(
                user_id=user_id,
                lesson_id=lesson_id,
                message_ids=payload.chat_history_ids or (),
            )

        # Phase 2: External retrieval + LLM calls with no DB transaction held open.
        try:
            retrieval = await self.retrieval_service.retrieve_for_question(
                lesson_id=lesson_id,
                question=cleaned_question,
                video_position_seconds=payload.video_position_seconds,
            )
        except AppError as exc:
            elapsed_ms = max(0, round((time.monotonic() - started_at) * 1000))
            await self._record_failed_qa_log(
                user_id=user_id,
                lesson_id=lesson_id,
                question=cleaned_question,
                video_position_seconds=payload.video_position_seconds,
                response_time_ms=elapsed_ms,
                prompt_version=None,
                created_at=now,
            )
            if exc.status_code == 504 or exc.code == "GATEWAY_TIMEOUT":
                raise AppError(
                    status_code=504,
                    code="AI_TIMEOUT",
                    message="AI xử lý quá lâu, vui lòng thử lại.",
                ) from exc
            if exc.status_code == 502 or exc.code == "BAD_GATEWAY":
                raise AppError(
                    status_code=502,
                    code="AI_PROVIDER_ERROR",
                    message="Dịch vụ AI tạm thời không khả dụng, vui lòng thử lại.",
                ) from exc
            raise

        if retrieval.is_out_of_scope:
            answer = retrieval.no_match_answer or build_no_match_answer(
                payload.video_position_seconds
            )
            sources: list[AISourceOut] = []
            is_out_of_scope = True
            prompt_version: str | None = None
            model_used: str | None = None
        else:
            prompt = build_rag_prompt(
                question=cleaned_question,
                sources=retrieval.sources,
                lesson_title=lesson_ctx.lesson_title,
                video_position_seconds=payload.video_position_seconds,
                chat_history=chat_history,
            )
            prompt_version = prompt.version
            try:
                llm_result = await self.llm_adapter.generate_answer(
                    system_prompt=prompt.system_prompt,
                    user_prompt=prompt.user_prompt,
                    primary_model=runtime_cfg.llm_primary_model,
                    fallback_model=runtime_cfg.llm_fallback_model,
                )
            except LLMError as exc:
                elapsed_ms = max(0, round((time.monotonic() - started_at) * 1000))
                await self._record_failed_qa_log(
                    user_id=user_id,
                    lesson_id=lesson_id,
                    question=cleaned_question,
                    video_position_seconds=payload.video_position_seconds,
                    response_time_ms=elapsed_ms,
                    prompt_version=prompt_version,
                    created_at=now,
                )
                is_timeout = isinstance(exc, LLMTimeoutError) or exc.is_timeout
                raise AppError(
                    status_code=504 if is_timeout else 502,
                    code="AI_TIMEOUT" if is_timeout else "AI_PROVIDER_ERROR",
                    message=(
                        "AI xử lý quá lâu, vui lòng thử lại."
                        if is_timeout
                        else "Dịch vụ AI tạm thời không khả dụng, vui lòng thử lại."
                    ),
                ) from exc

            parsed = parse_rag_answer(
                llm_result.text,
                video_position_seconds=payload.video_position_seconds,
            )
            is_out_of_scope = parsed.is_out_of_scope
            answer = parsed.answer
            sources = [] if is_out_of_scope else retrieval.sources
            model_used = llm_result.model

        # Phase 3: Short DB write to re-verify daily quota and persist QA log.
        processing_time = max(0.0, round(time.monotonic() - started_at, 3))
        response_time_ms = max(0, round(processing_time * 1000))
        sources_payload = [src.model_dump(mode="json") for src in sources]

        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            current_used = await ai_repo.count_daily_qa_usage(
                user_id=user_id,
                day_start_utc=day_start_utc,
                day_end_utc=day_end_utc,
            )
            if current_used >= runtime_cfg.ai_qa_daily_limit:
                _raise_quota_exceeded(
                    daily_limit=runtime_cfg.ai_qa_daily_limit,
                    reset_at=next_midnight_local,
                )

            qa_log = await ai_repo.create_qa_log(
                user_id=user_id,
                lesson_id=lesson_id,
                question=cleaned_question,
                answer=answer,
                sources=sources_payload,
                video_position_seconds=payload.video_position_seconds,
                response_time_ms=response_time_ms,
                prompt_version=prompt_version,
                created_at=now,
            )
            await session.commit()

        questions_remaining = max(0, runtime_cfg.ai_qa_daily_limit - (current_used + 1))
        logger.info(
            "AI Q&A completed user=%s lesson=%s out_of_scope=%s model=%s prompt=%s "
            "sources=%d latency_ms=%d remaining=%d",
            user_id,
            lesson_id,
            is_out_of_scope,
            model_used or "none",
            prompt_version or "none",
            len(sources),
            response_time_ms,
            questions_remaining,
        )
        return AskAIResponse(
            id=qa_log.id,
            answer=answer,
            sources=sources,
            processing_time=processing_time,
            questions_remaining=questions_remaining,
            daily_limit=runtime_cfg.ai_qa_daily_limit,
            is_out_of_scope=is_out_of_scope,
        )

    async def _record_failed_qa_log(
        self,
        *,
        user_id: UUID,
        lesson_id: UUID,
        question: str,
        video_position_seconds: float | None,
        response_time_ms: int,
        prompt_version: str | None,
        created_at: datetime | None = None,
    ) -> None:
        """Persist failed Q&A attempt with ``answer=None`` without masking original error."""
        try:
            async with self.session_factory() as session:
                ai_repo = AIRepository(session)
                await ai_repo.create_qa_log(
                    user_id=user_id,
                    lesson_id=lesson_id,
                    question=question,
                    answer=None,
                    sources=None,
                    video_position_seconds=video_position_seconds,
                    response_time_ms=response_time_ms,
                    prompt_version=prompt_version,
                    created_at=created_at,
                )
                await session.commit()
        except Exception as exc:
            logger.warning("Failed to record failed AIQALog: %s", exc)

    async def get_chat_history(
        self,
        *,
        user_id: UUID,
        user_role: UserRole = UserRole.STUDENT,
        lesson_id: UUID,
        page: int = 1,
        page_size: int = 50,
        order: Literal["asc", "desc"] = "desc",
        now: datetime | None = None,
    ) -> ChatHistoryResponse:
        """Return paginated user/AI chat messages for ``lesson_id`` plus daily Q&A quota."""
        safe_page = max(1, page)
        safe_page_size = max(1, page_size)
        msg_start = (safe_page - 1) * safe_page_size
        msg_end = msg_start + safe_page_size
        log_offset = msg_start // 2
        log_limit = ((msg_end - 1) // 2) - log_offset + 1
        day_start_utc, day_end_utc, _ = local_day_bounds_utc(now=now)

        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            runtime_cfg = await ai_repo.get_runtime_config()
            _validate_lesson_enrollment_access(
                await ai_repo.get_lesson_qa_context(lesson_id=lesson_id, user_id=user_id),
                user_role=user_role,
            )
            used_today = await ai_repo.count_daily_qa_usage(
                user_id=user_id,
                day_start_utc=day_start_utc,
                day_end_utc=day_end_utc,
            )
            logs, total_logs = await ai_repo.list_chat_history_logs(
                user_id=user_id,
                lesson_id=lesson_id,
                offset=log_offset,
                limit=log_limit,
                order=order,
            )

        questions_remaining = max(0, runtime_cfg.ai_qa_daily_limit - used_today)
        total_messages = total_logs * 2
        if msg_start >= total_messages or not logs:
            return ChatHistoryResponse(
                data=[],
                total=total_messages,
                questions_remaining=questions_remaining,
                daily_limit=runtime_cfg.ai_qa_daily_limit,
            )

        expanded: list[ChatMessageOut] = []
        for log in logs:
            expanded.extend(_expand_qa_log_messages(log, order=order))

        slice_offset = msg_start % 2
        paged_messages = expanded[slice_offset : slice_offset + safe_page_size]
        return ChatHistoryResponse(
            data=paged_messages,
            total=total_messages,
            questions_remaining=questions_remaining,
            daily_limit=runtime_cfg.ai_qa_daily_limit,
        )

    async def get_suggested_questions(
        self,
        *,
        user_id: UUID,
        user_role: UserRole = UserRole.STUDENT,
        lesson_id: UUID,
    ) -> SuggestedQuestionsResponse:
        """Return 3–4 contextual starter questions for one lesson (Spec 08 §4.3)."""
        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            lesson_ctx = _validate_lesson_enrollment_access(
                await ai_repo.get_lesson_qa_context(lesson_id=lesson_id, user_id=user_id),
                user_role=user_role,
            )
            snippet_texts = await ai_repo.get_lesson_suggestion_texts(lesson_id=lesson_id, limit=4)

        suggestions = _build_suggested_questions(lesson_ctx.lesson_title, snippet_texts)
        return SuggestedQuestionsResponse(data=suggestions)

    async def submit_feedback(
        self,
        *,
        user_id: UUID,
        message_id: UUID,
        payload: AIFeedbackRequest,
    ) -> AIFeedbackResponse:
        """Record thumbs-up/down feedback on an owned AI Q&A message (Spec 08 §4.4)."""
        feedback_enum = AIFeedback(payload.feedback)
        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            updated = await ai_repo.update_qa_feedback(
                message_id=message_id,
                user_id=user_id,
                feedback=feedback_enum,
            )
            if updated is None:
                raise AppError(
                    status_code=404,
                    code="NOT_FOUND",
                    message="Không tìm thấy tin nhắn AI.",
                )
            await session.commit()

        return AIFeedbackResponse(
            message_id=updated.id,
            feedback=payload.feedback,
            message="Cảm ơn phản hồi của bạn.",
        )


def _serialize_summary_content(
    summary: str,
    key_timestamps: Sequence[KeyTimestampOut],
) -> str:
    payload = {
        "summary": summary,
        "key_timestamps": [item.model_dump(mode="json") for item in key_timestamps],
    }
    return json.dumps(payload, ensure_ascii=False)


def _deserialize_summary_content(raw_content: str) -> tuple[str, list[KeyTimestampOut]]:
    try:
        parsed = json.loads(raw_content)
    except ValueError:
        return raw_content, []

    if isinstance(parsed, dict) and isinstance(parsed.get("summary"), str):
        timestamps: list[KeyTimestampOut] = []
        raw_items = parsed.get("key_timestamps")
        if isinstance(raw_items, list):
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                try:
                    timestamps.append(KeyTimestampOut.model_validate(item))
                except ValidationError:
                    continue
        return parsed["summary"], timestamps

    return raw_content, []


def _raise_summary_quota_exceeded(*, daily_limit: int, reset_at: datetime) -> None:
    raise AppError(
        status_code=429,
        code="AI_QUOTA_EXCEEDED",
        message="Bạn đã sử dụng hết lượt tóm tắt AI hôm nay.",
        details={
            "summaries_remaining": 0,
            "daily_limit": daily_limit,
            "reset_at": reset_at.isoformat(),
        },
        headers={
            "X-AI-Summary-Remaining": "0",
            "X-AI-Summary-Daily-Limit": str(daily_limit),
        },
    )


class AISummaryService:
    """Orchestrates lesson/chapter transcript validation, summary caching, durable quota, and LLM calls."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
        llm_adapter: LLMProvider | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.llm_adapter = llm_adapter or create_llm_adapter()

    async def summarize_lesson(
        self,
        *,
        user_id: UUID,
        user_role: UserRole = UserRole.STUDENT,
        lesson_id: UUID,
        payload: SummarizeRequest,
        now: datetime | None = None,
    ) -> SummarizeResponse:
        """Generate or return a cached lesson/chapter summary without holding DB locks during LLM."""
        if payload.scope == "chapter" and payload.chapter_id is None:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Vui lòng cung cấp chapter_id khi tóm tắt theo chương.",
                details={"chapter_id": ["Field required when scope is 'chapter'"]},
            )

        started_at = time.monotonic()
        day_start_utc, day_end_utc, next_midnight_local = local_day_bounds_utc(now=now)
        db_scope = SummaryScope.CHAPTER if payload.scope == "chapter" else SummaryScope.LESSON
        target_chapter_id = payload.chapter_id if payload.scope == "chapter" else None

        # Phase 1: Access control, transcript check, cache lookup, and durable daily quota check.
        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            runtime_cfg = await ai_repo.get_runtime_config()
            lesson_ctx = _validate_lesson_access(
                await ai_repo.get_lesson_qa_context(lesson_id=lesson_id, user_id=user_id),
                user_role=user_role,
            )

            chapter_title: str | None = None
            if payload.scope == "chapter":
                assert target_chapter_id is not None
                chapter = await ai_repo.get_chapter_in_course(
                    chapter_id=target_chapter_id,
                    course_id=lesson_ctx.course_id,
                )
                if chapter is None:
                    raise AppError(
                        status_code=404,
                        code="NOT_FOUND",
                        message="Không tìm thấy chương học yêu cầu.",
                    )
                if (
                    user_role != UserRole.ADMIN
                    and not lesson_ctx.is_enrolled
                    and (
                        target_chapter_id != lesson_ctx.chapter_id
                        or await ai_repo.chapter_has_non_trial_lessons(target_chapter_id)
                    )
                ):
                    raise AppError(
                        status_code=403,
                        code="NOT_ENROLLED",
                        message="Vui lòng mua khóa học để tóm tắt toàn bộ chương học.",
                    )
                chapter_title = chapter.title
                transcript_version, segments = await ai_repo.get_chapter_transcript_for_summary(
                    target_chapter_id
                )
            else:
                transcript_version, segments = await ai_repo.get_lesson_transcript_for_summary(
                    lesson_id
                )

            if count_transcript_words(segments) < MIN_SUMMARY_TRANSCRIPT_WORDS:
                raise AppError(
                    status_code=400,
                    code="TRANSCRIPT_TOO_SHORT",
                    message="Nội dung bài giảng quá ngắn để tóm tắt.",
                )

            used_today = await ai_repo.count_daily_summary_usage(
                user_id=user_id,
                day_start_utc=day_start_utc,
                day_end_utc=day_end_utc,
            )
            cached = await ai_repo.get_cached_summary(
                lesson_id=lesson_id,
                scope=db_scope,
                chapter_id=target_chapter_id,
                transcript_version=transcript_version,
            )
            if cached is not None and not payload.force_regenerate:
                cached_text, cached_timestamps = _deserialize_summary_content(cached.content)
                remaining = max(0, runtime_cfg.ai_summary_daily_limit - used_today)
                return SummarizeResponse(
                    summary=cached_text,
                    key_timestamps=cached_timestamps,
                    is_cached=True,
                    generated_at=cached.created_at,
                    summaries_remaining=remaining,
                    daily_limit=runtime_cfg.ai_summary_daily_limit,
                )

            if used_today >= runtime_cfg.ai_summary_daily_limit:
                _raise_summary_quota_exceeded(
                    daily_limit=runtime_cfg.ai_summary_daily_limit,
                    reset_at=next_midnight_local,
                )

        # Phase 2: Call LLM outside any open DB transaction.
        prompt = build_summary_prompt(
            lesson_title=lesson_ctx.lesson_title,
            scope=payload.scope,
            chapter_title=chapter_title,
            segments=segments,
        )
        try:
            llm_result = await self.llm_adapter.generate_answer(
                system_prompt=prompt.system_prompt,
                user_prompt=prompt.user_prompt,
                primary_model=runtime_cfg.llm_primary_model,
                fallback_model=runtime_cfg.llm_fallback_model,
            )
        except LLMError as exc:
            is_timeout = isinstance(exc, LLMTimeoutError) or exc.is_timeout
            raise AppError(
                status_code=504 if is_timeout else 502,
                code="AI_TIMEOUT" if is_timeout else "AI_PROVIDER_ERROR",
                message=(
                    "AI xử lý tóm tắt quá lâu, vui lòng thử lại."
                    if is_timeout
                    else "Dịch vụ AI tạm thời không khả dụng, vui lòng thử lại."
                ),
            ) from exc

        parsed = parse_summary_output(llm_result.text, segments=segments)
        key_timestamps = [
            KeyTimestampOut(
                label=item.label,
                start_time=item.start_time,
                end_time=item.end_time,
            )
            for item in parsed.key_timestamps
        ]
        serialized = _serialize_summary_content(parsed.summary, key_timestamps)
        elapsed_ms = max(0, round((time.monotonic() - started_at) * 1000))

        # Phase 3: Re-verify quota, atomically persist summary cache, and record usage log.
        async with self.session_factory() as session:
            ai_repo = AIRepository(session)
            current_used = await ai_repo.count_daily_summary_usage(
                user_id=user_id,
                day_start_utc=day_start_utc,
                day_end_utc=day_end_utc,
            )
            if current_used >= runtime_cfg.ai_summary_daily_limit:
                _raise_summary_quota_exceeded(
                    daily_limit=runtime_cfg.ai_summary_daily_limit,
                    reset_at=next_midnight_local,
                )

            saved = await ai_repo.upsert_summary(
                lesson_id=lesson_id,
                scope=db_scope,
                chapter_id=target_chapter_id,
                content=serialized,
                model=llm_result.model,
                transcript_version=transcript_version,
                created_at=now,
            )
            await ai_repo.create_summary_log(
                user_id=user_id,
                lesson_id=lesson_id,
                scope=db_scope,
                chapter_id=target_chapter_id,
                summary_id=saved.id,
                is_cached=False,
                model=llm_result.model,
                response_time_ms=elapsed_ms,
                created_at=now,
            )
            await session.commit()

        summaries_remaining = max(0, runtime_cfg.ai_summary_daily_limit - (current_used + 1))
        logger.info(
            "AI Summary completed user=%s lesson=%s scope=%s model=%s latency_ms=%d remaining=%d",
            user_id,
            lesson_id,
            payload.scope,
            llm_result.model,
            llm_result.latency_ms,
            summaries_remaining,
        )
        return SummarizeResponse(
            summary=parsed.summary,
            key_timestamps=key_timestamps,
            is_cached=False,
            generated_at=saved.created_at,
            summaries_remaining=summaries_remaining,
            daily_limit=runtime_cfg.ai_summary_daily_limit,
        )
