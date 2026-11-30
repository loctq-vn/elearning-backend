"""Integration tests for E2.01–E2.04 RAG Q&A, citation, quota, scope, and error behavior."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.adapters.ai.embeddings import EmbeddingError
from app.adapters.ai.llm import (
    LLMGenerateResult,
    LLMProviderError,
    LLMTimeoutError,
)
from app.adapters.ai.prompts import OUT_OF_SCOPE_SENTINEL, QA_PROMPT_VERSION
from app.core.errors import AppError
from app.db.models.schema import (
    AIQALog,
    Category,
    Chapter,
    ChunkEmbedding,
    Course,
    CourseStatus,
    Enrollment,
    Lesson,
    LessonChunk,
    Transcript,
    User,
    UserRole,
    Video,
    VideoOverallStatus,
)
from app.db.session import async_session_factory
from app.modules.ai.repository import AIRepository, local_day_bounds_utc
from app.modules.ai.schemas import AskAIRequest
from app.modules.ai.service import AIQAService


def _unit_vec_at(dim_scores: dict[int, float], dim: int = 1536) -> list[float]:
    vec = [0.0] * dim
    for idx, val in dim_scores.items():
        vec[idx] = val
    norm = math.sqrt(sum(v * v for v in vec))
    assert norm > 0.0
    return [v / norm for v in vec]


class _StubEmbeddingAdapter:
    def __init__(
        self,
        query_vector: list[float] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.query_vector = query_vector or _unit_vec_at({0: 1.0})
        self.error = error

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[list[float]]:
        return [self.query_vector for _ in texts]

    async def embed_query(
        self,
        text: str,
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[float]:
        if self.error is not None:
            raise self.error
        return self.query_vector


class _StubLLMAdapter:
    def __init__(
        self,
        response_text: str = "Hàm đệ quy tự gọi lại chính nó và cần có base case [01:00].",
        *,
        model: str = "gemini-3.5-flash-lite",
        error: Exception | None = None,
    ) -> None:
        self.response_text = response_text
        self.model = model
        self.error = error
        self.calls: list[dict[str, str | None]] = []

    async def generate_answer(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        primary_model: str | None = None,
        fallback_model: str | None = None,
    ) -> LLMGenerateResult:
        self.calls.append(
            {
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "primary_model": primary_model,
                "fallback_model": fallback_model,
            }
        )
        if self.error is not None:
            raise self.error
        return LLMGenerateResult(
            text=self.response_text,
            model=self.model,
            latency_ms=120,
            used_fallback=False,
        )


async def _seed_qa_fixture() -> dict[str, UUID]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        enrolled_student = User(
            id=uuid4(),
            full_name="Enrolled Student",
            email=f"e2_enrolled_{suffix}@example.com",
            password_hash="fakehash",
            role=UserRole.STUDENT,
        )
        outsider_student = User(
            id=uuid4(),
            full_name="Outsider Student",
            email=f"e2_outsider_{suffix}@example.com",
            password_hash="fakehash",
            role=UserRole.STUDENT,
        )
        cat = Category(id=uuid4(), name=f"E2 Cat {suffix}", slug=f"e2-cat-{suffix}")
        course = Course(
            id=uuid4(),
            title=f"E2 Course {suffix}",
            category_id=cat.id,
            price=299000,
            status=CourseStatus.PUBLISHED,
            created_by=enrolled_student.id,
        )
        chapter = Chapter(id=uuid4(), course_id=course.id, title="Ch 1", order_index=0)
        lesson_ready = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài 3: Đệ quy",
            order_index=0,
            is_trial_allowed=False,
        )
        lesson_processing = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài 4: Đang xử lý",
            order_index=1,
            is_trial_allowed=True,
        )
        video_ready = Video(
            id=uuid4(),
            lesson_id=lesson_ready.id,
            original_filename="lesson3.mp4",
            file_size_bytes=1024,
            mime_type="video/mp4",
            overall_status=VideoOverallStatus.COMPLETED,
        )
        video_processing = Video(
            id=uuid4(),
            lesson_id=lesson_processing.id,
            original_filename="lesson4.mp4",
            file_size_bytes=1024,
            mime_type="video/mp4",
            overall_status=VideoOverallStatus.PROCESSING,
        )
        enrollment = Enrollment(
            id=uuid4(),
            user_id=enrolled_student.id,
            course_id=course.id,
            source="paid",
        )
        transcript = Transcript(
            id=uuid4(),
            lesson_id=lesson_ready.id,
            video_id=video_ready.id,
            language="vi",
            version=1,
        )

        def vec_with_sim(sim: float, ortho_idx: int) -> list[float]:
            sin_val = math.sqrt(max(0.0, 1.0 - sim * sim))
            return _unit_vec_at({0: sim, ortho_idx: sin_val})

        chunk_1 = LessonChunk(
            id=uuid4(),
            lesson_id=lesson_ready.id,
            transcript_id=transcript.id,
            transcript_version=1,
            chunk_index=0,
            text="Đệ quy là kỹ thuật một hàm tự gọi lại chính nó để chia nhỏ bài toán.",
            start_time=60.0,
            end_time=95.0,
            chunk_config_version="c1",
            is_active=True,
        )
        chunk_2 = LessonChunk(
            id=uuid4(),
            lesson_id=lesson_ready.id,
            transcript_id=transcript.id,
            transcript_version=1,
            chunk_index=1,
            text="Điều kiện dừng (base case) giúp hàm đệ quy kết thúc an toàn.",
            start_time=180.0,
            end_time=215.0,
            chunk_config_version="c1",
            is_active=True,
        )
        emb_1 = ChunkEmbedding(
            id=uuid4(),
            chunk_id=chunk_1.id,
            embedding=vec_with_sim(0.88, 1),
            embedding_model="gemini-embedding-2",
            embedding_version="v1",
            embedding_dim=1536,
        )
        emb_2 = ChunkEmbedding(
            id=uuid4(),
            chunk_id=chunk_2.id,
            embedding=vec_with_sim(0.81, 2),
            embedding_model="gemini-embedding-2",
            embedding_version="v1",
            embedding_dim=1536,
        )

        session.add_all([enrolled_student, outsider_student, cat])
        await session.flush()
        session.add(course)
        await session.flush()
        session.add(chapter)
        await session.flush()
        session.add_all([lesson_ready, lesson_processing])
        await session.flush()
        session.add_all([video_ready, video_processing, enrollment])
        await session.flush()
        session.add(transcript)
        await session.flush()
        session.add_all([chunk_1, chunk_2])
        await session.flush()
        session.add_all([emb_1, emb_2])
        await session.commit()

        return {
            "enrolled_id": enrolled_student.id,
            "outsider_id": outsider_student.id,
            "cat_id": cat.id,
            "course_id": course.id,
            "lesson_ready_id": lesson_ready.id,
            "lesson_processing_id": lesson_processing.id,
            "chunk_1_id": chunk_1.id,
            "chunk_2_id": chunk_2.id,
        }


async def _cleanup_qa_fixture(ids: dict[str, UUID]) -> None:
    async with async_session_factory() as session:
        for cls, key in (
            (Course, "course_id"),
            (Category, "cat_id"),
            (User, "enrolled_id"),
            (User, "outsider_id"),
        ):
            obj = await session.get(cls, ids[key])
            if obj is not None:
                await session.delete(obj)
        await session.commit()


def test_local_day_bounds_utc_plus_7_midnight_boundary() -> None:
    """E2.04: Verify daily quota boundary aligns with 00:00 Asia/Ho_Chi_Minh (UTC+7)."""
    # 2026-12-06 23:30 UTC+7 == 2026-12-06 16:30 UTC
    before_midnight = datetime(2026, 12, 6, 16, 30, 0, tzinfo=timezone.utc)
    start_1, end_1, reset_1 = local_day_bounds_utc(now=before_midnight, tz_name="Asia/Ho_Chi_Minh")

    # 2026-12-07 00:05 UTC+7 == 2026-12-06 17:05 UTC
    after_midnight = datetime(2026, 12, 6, 17, 5, 0, tzinfo=timezone.utc)
    start_2, end_2, _ = local_day_bounds_utc(now=after_midnight, tz_name="Asia/Ho_Chi_Minh")

    assert start_1 == datetime(2026, 12, 5, 17, 0, 0, tzinfo=timezone.utc)
    assert end_1 == datetime(2026, 12, 6, 17, 0, 0, tzinfo=timezone.utc)
    assert reset_1.utcoffset() == timedelta(hours=7)
    assert start_2 == end_1
    assert end_2 == datetime(2026, 12, 7, 17, 0, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_ai_qa_in_scope_citations_history_and_logging() -> None:
    """E2.01 + E2.03: End-to-end RAG Q&A returns citations/timestamps, logs QA, and passes multi-turn history."""
    ids = await _seed_qa_fixture()
    try:
        llm_stub = _StubLLMAdapter(
            response_text="Đệ quy là kỹ thuật hàm tự gọi lại chính nó [01:00], cần base case [03:00]."
        )
        service = AIQAService(
            embedding_adapter=_StubEmbeddingAdapter(_unit_vec_at({0: 1.0})),
            llm_adapter=llm_stub,
        )
        fixed_now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)

        res1 = await service.ask_question(
            user_id=ids["enrolled_id"],
            lesson_id=ids["lesson_ready_id"],
            payload=AskAIRequest(
                question="Đệ quy là gì và cần điều kiện gì?",
                video_position_seconds=65.0,
            ),
            now=fixed_now,
        )

        assert res1.is_out_of_scope is False
        assert "base case" in res1.answer
        assert len(res1.sources) == 2
        assert res1.sources[0].chunk_id == ids["chunk_1_id"]
        assert res1.sources[0].start_time == 60.0
        assert res1.sources[0].end_time == 95.0
        assert res1.sources[0].relevance_score == pytest.approx(0.88, abs=1e-4)
        assert res1.daily_limit == 50
        assert res1.questions_remaining == 49
        assert len(llm_stub.calls) == 1
        assert "Bài 3: Đệ quy" in (llm_stub.calls[0]["user_prompt"] or "")

        # Multi-turn follow-up referencing res1.id passes chat_history into prompt and decrements quota
        res2 = await service.ask_question(
            user_id=ids["enrolled_id"],
            lesson_id=ids["lesson_ready_id"],
            payload=AskAIRequest(
                question="Nếu thiếu base case thì sao?",
                video_position_seconds=185.0,
                chat_history_ids=[res1.id],
            ),
            now=fixed_now + timedelta(minutes=1),
        )
        assert res2.questions_remaining == 48
        assert "Đệ quy là gì và cần điều kiện gì?" in (llm_stub.calls[1]["user_prompt"] or "")

        # Verify persisted AIQALog row shape
        async with async_session_factory() as session:
            log_row = (
                await session.execute(select(AIQALog).where(AIQALog.id == res1.id))
            ).scalar_one()
            assert log_row.prompt_version == QA_PROMPT_VERSION
            assert log_row.video_position_seconds == 65.0
            assert log_row.response_time_ms is not None and log_row.response_time_ms >= 0
            assert isinstance(log_row.sources, list) and len(log_row.sources) == 2
            assert log_row.sources[0]["chunk_id"] == str(ids["chunk_1_id"])
    finally:
        await _cleanup_qa_fixture(ids)


@pytest.mark.asyncio
async def test_ai_qa_scope_validation_and_out_of_scope_behaviors() -> None:
    """E2.04: Verify question validation, enrollment/video guards, and no-LLM out-of-scope handling."""
    ids = await _seed_qa_fixture()
    try:
        llm_stub = _StubLLMAdapter()
        service = AIQAService(
            embedding_adapter=_StubEmbeddingAdapter(_unit_vec_at({0: 1.0})),
            llm_adapter=llm_stub,
        )

        # 1. Question < 5 chars -> 400 QUESTION_TOO_SHORT
        with pytest.raises(AppError) as short_exc:
            await service.ask_question(
                user_id=ids["enrolled_id"],
                lesson_id=ids["lesson_ready_id"],
                payload=AskAIRequest(question="Hi", video_position_seconds=10.0),
            )
        assert short_exc.value.status_code == 400
        assert short_exc.value.code == "QUESTION_TOO_SHORT"

        # 2. Question > 500 chars -> 400 VALIDATION_ERROR
        with pytest.raises(AppError) as long_exc:
            await service.ask_question(
                user_id=ids["enrolled_id"],
                lesson_id=ids["lesson_ready_id"],
                payload=AskAIRequest(question="a" * 501, video_position_seconds=10.0),
            )
        assert long_exc.value.status_code == 400
        assert long_exc.value.code == "VALIDATION_ERROR"

        # 3. Not enrolled -> 403 NOT_ENROLLED
        with pytest.raises(AppError) as auth_exc:
            await service.ask_question(
                user_id=ids["outsider_id"],
                lesson_id=ids["lesson_ready_id"],
                payload=AskAIRequest(question="Đệ quy là gì?", video_position_seconds=10.0),
            )
        assert auth_exc.value.status_code == 403
        assert auth_exc.value.code == "NOT_ENROLLED"

        # 4. Video not completed -> 422 VIDEO_NOT_READY
        with pytest.raises(AppError) as video_exc:
            await service.ask_question(
                user_id=ids["enrolled_id"],
                lesson_id=ids["lesson_processing_id"],
                payload=AskAIRequest(question="Bài này nói gì?", video_position_seconds=10.0),
            )
        assert video_exc.value.status_code == 422
        assert video_exc.value.code == "VIDEO_NOT_READY"

        # 5. Retrieval below threshold (orthogonal query vector) -> HTTP 200 out-of-scope, LLM NOT called, still counts quota
        oos_service = AIQAService(
            embedding_adapter=_StubEmbeddingAdapter(_unit_vec_at({99: 1.0})),
            llm_adapter=llm_stub,
        )
        oos_res = await oos_service.ask_question(
            user_id=ids["enrolled_id"],
            lesson_id=ids["lesson_ready_id"],
            payload=AskAIRequest(question="Hôm nay thời tiết thế nào?", video_position_seconds=125.0),
        )
        assert oos_res.is_out_of_scope is True
        assert oos_res.sources == []
        assert "02:05" in oos_res.answer
        assert oos_res.questions_remaining == 49
        assert len(llm_stub.calls) == 0

        # 6. LLM itself returns [OUT_OF_SCOPE] -> sources cleared & is_out_of_scope=True
        llm_oos = _StubLLMAdapter(
            response_text=f"{OUT_OF_SCOPE_SENTINEL} Bài giảng không nhắc tới Docker."
        )
        llm_oos_service = AIQAService(
            embedding_adapter=_StubEmbeddingAdapter(_unit_vec_at({0: 1.0})),
            llm_adapter=llm_oos,
        )
        llm_oos_res = await llm_oos_service.ask_question(
            user_id=ids["enrolled_id"],
            lesson_id=ids["lesson_ready_id"],
            payload=AskAIRequest(question="Docker hoạt động thế nào?", video_position_seconds=60.0),
        )
        assert llm_oos_res.is_out_of_scope is True
        assert llm_oos_res.sources == []
        assert llm_oos_res.answer == "Bài giảng không nhắc tới Docker."
        assert llm_oos_res.questions_remaining == 48
    finally:
        await _cleanup_qa_fixture(ids)


@pytest.mark.asyncio
async def test_ai_qa_quota_limit_and_provider_error_logging() -> None:
    """E2.04: Verify daily quota 429 AI_QUOTA_EXCEEDED and 504/502 failed log behavior."""
    ids = await _seed_qa_fixture()
    try:
        # 1. LLM timeout -> 504 AI_TIMEOUT, writes AIQALog with answer=None, does NOT consume quota
        timeout_service = AIQAService(
            embedding_adapter=_StubEmbeddingAdapter(_unit_vec_at({0: 1.0})),
            llm_adapter=_StubLLMAdapter(error=LLMTimeoutError("timeout after 30s")),
        )
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
        with pytest.raises(AppError) as timeout_exc:
            await timeout_service.ask_question(
                user_id=ids["enrolled_id"],
                lesson_id=ids["lesson_ready_id"],
                payload=AskAIRequest(question="Đệ quy hoạt động ra sao?", video_position_seconds=60.0),
                now=now,
            )
        assert timeout_exc.value.status_code == 504
        assert timeout_exc.value.code == "AI_TIMEOUT"

        # 2. Embedding provider error -> 502 AI_PROVIDER_ERROR, writes AIQALog with answer=None
        embed_fail_service = AIQAService(
            embedding_adapter=_StubEmbeddingAdapter(error=EmbeddingError("503 down")),
            llm_adapter=_StubLLMAdapter(),
        )
        with pytest.raises(AppError) as provider_exc:
            await embed_fail_service.ask_question(
                user_id=ids["enrolled_id"],
                lesson_id=ids["lesson_ready_id"],
                payload=AskAIRequest(question="Đệ quy hoạt động ra sao?", video_position_seconds=60.0),
                now=now,
            )
        assert provider_exc.value.status_code == 502
        assert provider_exc.value.code == "AI_PROVIDER_ERROR"

        # 3. LLM provider error -> 502 AI_PROVIDER_ERROR
        llm_fail_service = AIQAService(
            embedding_adapter=_StubEmbeddingAdapter(_unit_vec_at({0: 1.0})),
            llm_adapter=_StubLLMAdapter(error=LLMProviderError("503 overloaded", status_code=503)),
        )
        with pytest.raises(AppError) as llm_err_exc:
            await llm_fail_service.ask_question(
                user_id=ids["enrolled_id"],
                lesson_id=ids["lesson_ready_id"],
                payload=AskAIRequest(question="Đệ quy hoạt động ra sao?", video_position_seconds=60.0),
                now=now,
            )
        assert llm_err_exc.value.status_code == 502
        assert llm_err_exc.value.code == "AI_PROVIDER_ERROR"

        # Verify failed attempts were logged with answer=None and quota usage is still 0
        day_start_utc, day_end_utc, _ = local_day_bounds_utc(now=now)
        async with async_session_factory() as session:
            logs = (
                await session.execute(
                    select(AIQALog).where(AIQALog.user_id == ids["enrolled_id"])
                )
            ).scalars().all()
            assert len(logs) == 3
            assert all(log.answer is None for log in logs)

            repo = AIRepository(session)
            assert (
                await repo.count_daily_qa_usage(
                    user_id=ids["enrolled_id"],
                    day_start_utc=day_start_utc,
                    day_end_utc=day_end_utc,
                )
                == 0
            )

            # Seed 50 completed logs today to saturate daily quota
            for idx in range(50):
                await repo.create_qa_log(
                    user_id=ids["enrolled_id"],
                    lesson_id=ids["lesson_ready_id"],
                    question=f"Câu hỏi thứ {idx + 1}",
                    answer="Đã trả lời.",
                    sources=[],
                    video_position_seconds=10.0,
                    response_time_ms=50,
                    prompt_version=QA_PROMPT_VERSION,
                    created_at=now - timedelta(minutes=idx + 1),
                )
            await session.commit()

        # 4. 51st question today -> 429 AI_QUOTA_EXCEEDED with headers
        ok_service = AIQAService(
            embedding_adapter=_StubEmbeddingAdapter(_unit_vec_at({0: 1.0})),
            llm_adapter=_StubLLMAdapter(),
        )
        with pytest.raises(AppError) as quota_exc:
            await ok_service.ask_question(
                user_id=ids["enrolled_id"],
                lesson_id=ids["lesson_ready_id"],
                payload=AskAIRequest(question="Câu hỏi vượt quota?", video_position_seconds=10.0),
                now=now,
            )
        assert quota_exc.value.status_code == 429
        assert quota_exc.value.code == "AI_QUOTA_EXCEEDED"
        assert quota_exc.value.headers == {
            "X-AI-Questions-Remaining": "0",
            "X-AI-Daily-Limit": "50",
        }

        # 5. Next calendar day in Asia/Ho_Chi_Minh resets quota
        next_day_vn = datetime(2026, 12, 6, 17, 1, 0, tzinfo=timezone.utc)  # 00:01 UTC+7 on Dec 7
        reset_res = await ok_service.ask_question(
            user_id=ids["enrolled_id"],
            lesson_id=ids["lesson_ready_id"],
            payload=AskAIRequest(question="Câu hỏi ngày mới?", video_position_seconds=60.0),
            now=next_day_vn,
        )
        assert reset_res.questions_remaining == 49
    finally:
        await _cleanup_qa_fixture(ids)
