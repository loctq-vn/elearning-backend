"""Unit and integration tests for E1.01–E1.03 AI retrieval (Spec 08 §4.1, Spec 11 §8)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from uuid import UUID, uuid4

import pytest

from app.adapters.ai.embeddings import EmbeddingError
from app.core.errors import AppError
from app.db.models.schema import (
    Category,
    Chapter,
    ChunkEmbedding,
    Course,
    CourseStatus,
    Lesson,
    LessonChunk,
    Transcript,
    User,
    UserRole,
)
from app.db.session import async_session_factory
from app.modules.ai.repository import AIRepository, VectorSearchMatch
from app.modules.ai.service import (
    NO_MATCH_BASE_ANSWER,
    AIRetrievalService,
    build_no_match_answer,
    compute_effective_distance,
    rank_and_filter_candidates,
)


def _unit_vec_at(dim_scores: dict[int, float], dim: int = 1536) -> list[float]:
    """Build a unit-normalized 1536-dim vector for exact cosine similarity tests."""
    vec = [0.0] * dim
    for idx, val in dim_scores.items():
        vec[idx] = val
    norm = math.sqrt(sum(v * v for v in vec))
    assert norm > 0.0
    return [v / norm for v in vec]


class _StubQueryEmbeddingAdapter:
    """Offline embedding stub returning deterministic unit vectors per query keyword."""

    def __init__(
        self,
        query_vector: list[float] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.query_vector = query_vector or _unit_vec_at({0: 1.0})
        self.error = error
        self.query_calls: list[tuple[str, str | None, int | None]] = []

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
        self.query_calls.append((text, model, dimensions))
        if self.error is not None:
            raise self.error
        return self.query_vector


async def _create_two_lessons_with_chunks() -> dict[str, UUID]:
    """Seed two lessons in DB with controlled active/inactive chunks and embeddings."""
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        user = User(
            id=uuid4(),
            full_name="E1 Retrieval Tester",
            email=f"e1_retrieval_{suffix}@example.com",
            password_hash="fakehash",
            role=UserRole.ADMIN,
        )
        cat = Category(id=uuid4(), name=f"E1 Cat {suffix}", slug=f"e1-cat-{suffix}")
        course = Course(
            id=uuid4(),
            title=f"E1 Course {suffix}",
            category_id=cat.id,
            price=0,
            status=CourseStatus.PUBLISHED,
            created_by=user.id,
        )
        chapter = Chapter(id=uuid4(), course_id=course.id, title="Ch 1", order_index=0)
        lesson_a = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Lesson A",
            order_index=0,
        )
        lesson_b = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Lesson B",
            order_index=1,
        )
        lesson_empty = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Lesson Empty",
            order_index=2,
        )
        transcript_a = Transcript(
            id=uuid4(),
            lesson_id=lesson_a.id,
            language="vi",
            version=2,
        )
        transcript_b = Transcript(
            id=uuid4(),
            lesson_id=lesson_b.id,
            language="vi",
            version=1,
        )

        session.add_all([user, cat])
        await session.flush()
        session.add(course)
        await session.flush()
        session.add(chapter)
        await session.flush()
        session.add_all([lesson_a, lesson_b, lesson_empty])
        await session.flush()
        session.add_all([transcript_a, transcript_b])
        await session.flush()

        # Controlled unit vectors relative to query vec_q = (1, 0, 0, ...)
        # similarity(vec_q, [cos_theta, sin_theta, ...]) == cos_theta
        def vec_with_sim(sim: float, ortho_idx: int) -> list[float]:
            sin_val = math.sqrt(max(0.0, 1.0 - sim * sim))
            return _unit_vec_at({0: sim, ortho_idx: sin_val})

        # Lesson A active chunks:
        # 1) Distant chunk with sim=0.80 at start_time=500s
        # 2) Nearby chunk with sim=0.78 at start_time=60s (should overtake #1 when t=60s)
        # 3) Below-threshold chunk at exact t=60s with sim=0.65 (must be filtered out)
        # 4) Inactive old chunk with sim=0.99 (must never be returned)
        chunk_a_distant = LessonChunk(
            id=uuid4(),
            lesson_id=lesson_a.id,
            transcript_id=transcript_a.id,
            transcript_version=2,
            chunk_index=0,
            text="Đoạn xa mốc xem nhưng có độ tương đồng gốc 0.80.",
            start_time=500.0,
            end_time=530.0,
            chunk_config_version="c1",
            is_active=True,
        )
        chunk_a_nearby = LessonChunk(
            id=uuid4(),
            lesson_id=lesson_a.id,
            transcript_id=transcript_a.id,
            transcript_version=2,
            chunk_index=1,
            text="Đoạn gần mốc xem có độ tương đồng gốc 0.78.",
            start_time=60.0,
            end_time=90.0,
            chunk_config_version="c1",
            is_active=True,
        )
        chunk_a_low = LessonChunk(
            id=uuid4(),
            lesson_id=lesson_a.id,
            transcript_id=transcript_a.id,
            transcript_version=2,
            chunk_index=2,
            text="Đoạn ngay mốc xem nhưng dưới ngưỡng 0.72.",
            start_time=60.0,
            end_time=80.0,
            chunk_config_version="c1",
            is_active=True,
        )
        chunk_a_inactive = LessonChunk(
            id=uuid4(),
            lesson_id=lesson_a.id,
            transcript_id=transcript_a.id,
            transcript_version=1,
            chunk_index=0,
            text="Phiên bản cũ đã tắt hiệu lực.",
            start_time=60.0,
            end_time=80.0,
            chunk_config_version="c1",
            is_active=False,
        )
        # Lesson B active chunk with sim=0.98 (must never leak into Lesson A queries)
        chunk_b = LessonChunk(
            id=uuid4(),
            lesson_id=lesson_b.id,
            transcript_id=transcript_b.id,
            transcript_version=1,
            chunk_index=0,
            text="Nội dung của bài giảng B không được rò rỉ sang bài A.",
            start_time=60.0,
            end_time=90.0,
            chunk_config_version="c1",
            is_active=True,
        )
        session.add_all(
            [chunk_a_distant, chunk_a_nearby, chunk_a_low, chunk_a_inactive, chunk_b]
        )
        await session.flush()

        embeddings = [
            ChunkEmbedding(
                id=uuid4(),
                chunk_id=chunk_a_distant.id,
                embedding=vec_with_sim(0.80, 1),
                embedding_model="gemini-embedding-2",
                embedding_version="v1",
                embedding_dim=1536,
            ),
            ChunkEmbedding(
                id=uuid4(),
                chunk_id=chunk_a_nearby.id,
                embedding=vec_with_sim(0.78, 2),
                embedding_model="gemini-embedding-2",
                embedding_version="v1",
                embedding_dim=1536,
            ),
            ChunkEmbedding(
                id=uuid4(),
                chunk_id=chunk_a_low.id,
                embedding=vec_with_sim(0.65, 3),
                embedding_model="gemini-embedding-2",
                embedding_version="v1",
                embedding_dim=1536,
            ),
            ChunkEmbedding(
                id=uuid4(),
                chunk_id=chunk_a_inactive.id,
                embedding=vec_with_sim(0.99, 4),
                embedding_model="gemini-embedding-2",
                embedding_version="v1",
                embedding_dim=1536,
            ),
            # Also store a non-active v0 embedding on chunk_a_nearby to ensure version isolation
            ChunkEmbedding(
                id=uuid4(),
                chunk_id=chunk_a_nearby.id,
                embedding=_unit_vec_at({5: 1.0}),
                embedding_model="legacy-model",
                embedding_version="v0",
                embedding_dim=1536,
            ),
            ChunkEmbedding(
                id=uuid4(),
                chunk_id=chunk_b.id,
                embedding=vec_with_sim(0.98, 6),
                embedding_model="gemini-embedding-2",
                embedding_version="v1",
                embedding_dim=1536,
            ),
        ]
        session.add_all(embeddings)
        await session.commit()

        return {
            "user_id": user.id,
            "cat_id": cat.id,
            "course_id": course.id,
            "lesson_a_id": lesson_a.id,
            "lesson_b_id": lesson_b.id,
            "lesson_empty_id": lesson_empty.id,
            "chunk_a_distant_id": chunk_a_distant.id,
            "chunk_a_nearby_id": chunk_a_nearby.id,
            "chunk_a_low_id": chunk_a_low.id,
            "chunk_a_inactive_id": chunk_a_inactive.id,
            "chunk_b_id": chunk_b.id,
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


def test_temporal_weighting_formula_exact_values() -> None:
    """E1.02: Verify d' = d - w * max(0, 1 - |s - t| / W) across boundary cases."""
    # Exact timestamp match -> max bonus 0.05
    assert compute_effective_distance(
        cosine_distance=0.25,
        chunk_start_time=120.0,
        video_position_seconds=120.0,
        time_window_seconds=120,
        time_weight=0.05,
    ) == pytest.approx(0.20)

    # Halfway inside window -> half bonus 0.025
    assert compute_effective_distance(
        cosine_distance=0.25,
        chunk_start_time=180.0,
        video_position_seconds=120.0,
        time_window_seconds=120,
        time_weight=0.05,
    ) == pytest.approx(0.225)

    # Exactly on and outside 120s window -> zero bonus
    assert compute_effective_distance(
        cosine_distance=0.25,
        chunk_start_time=240.0,
        video_position_seconds=120.0,
        time_window_seconds=120,
        time_weight=0.05,
    ) == pytest.approx(0.25)
    assert compute_effective_distance(
        cosine_distance=0.25,
        chunk_start_time=500.0,
        video_position_seconds=120.0,
        time_window_seconds=120,
        time_weight=0.05,
    ) == pytest.approx(0.25)

    # Missing timestamp or video position -> zero bonus
    assert compute_effective_distance(
        cosine_distance=0.25,
        chunk_start_time=None,
        video_position_seconds=120.0,
        time_window_seconds=120,
        time_weight=0.05,
    ) == pytest.approx(0.25)


def test_rank_and_filter_temporal_boost_and_raw_threshold() -> None:
    """E1.02: Temporal boost promotes nearby candidates before Top-K, threshold uses raw d."""
    candidates = [
        VectorSearchMatch(
            chunk_id=uuid4(),
            chunk_index=i,
            text=f"Distant {i}",
            start_time=600.0 + i * 10,
            end_time=610.0 + i * 10,
            transcript_version=1,
            chunk_config_version="c1",
            cosine_distance=0.23 + i * 0.01,
            similarity=1.0 - (0.23 + i * 0.01),
        )
        for i in range(5)
    ]
    nearby_valid = VectorSearchMatch(
        chunk_id=uuid4(),
        chunk_index=10,
        text="Nearby valid",
        start_time=100.0,
        end_time=130.0,
        transcript_version=1,
        chunk_config_version="c1",
        cosine_distance=0.275,  # raw similarity = 0.725 >= 0.72, d' = 0.225 < 0.23
        similarity=0.725,
    )
    nearby_below_threshold = VectorSearchMatch(
        chunk_id=uuid4(),
        chunk_index=11,
        text="Nearby below threshold",
        start_time=100.0,
        end_time=120.0,
        transcript_version=1,
        chunk_config_version="c1",
        cosine_distance=0.30,  # raw similarity = 0.70 < 0.72, even though d' = 0.25 < 0.28!
        similarity=0.70,
    )
    all_candidates = [*candidates, nearby_valid, nearby_below_threshold]

    ranked = rank_and_filter_candidates(
        all_candidates,
        video_position_seconds=100.0,
        top_k=5,
        similarity_threshold=0.72,
        time_window_seconds=120,
        time_weight=0.05,
    )

    # Top-5 by d': nearby_valid (0.225), distant 0 (0.23), distant 1 (0.24),
    # distant 2 (0.25), nearby_below_threshold (0.25 -> dropped by raw 0.72 threshold!).
    assert ranked[0].chunk_id == nearby_valid.chunk_id
    assert all(m.chunk_id != nearby_below_threshold.chunk_id for m in ranked)
    assert all(m.similarity >= 0.72 for m in ranked)
    assert len(ranked) == 4


def test_no_match_answer_format() -> None:
    """E1.03: Out-of-scope refusal suggests nearest video timestamp when provided."""
    with_ts = build_no_match_answer(125.0)
    assert "02:05" in with_ts
    assert "không nằm trong phạm vi bài giảng" in with_ts

    without_ts = build_no_match_answer(None)
    assert without_ts == NO_MATCH_BASE_ANSWER


@pytest.mark.asyncio
async def test_retrieval_runtime_config_reads_retrieval_settings() -> None:
    """E1.01/E1.02: AIRepository loads retrieval settings matching Spec 08 §12.5 defaults."""
    async with async_session_factory() as session:
        cfg = await AIRepository(session).get_runtime_config()
    assert cfg.retrieval_top_k == 5
    assert cfg.retrieval_similarity_threshold == pytest.approx(0.72)
    assert cfg.retrieval_time_window_seconds == 120
    assert cfg.retrieval_time_weight == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_retrieval_service_scope_weighting_and_threshold_e2e() -> None:
    """E1.01 + E1.02: Verify lesson/version isolation, temporal re-ranking, and 0.72 cutoff."""
    ids = await _create_two_lessons_with_chunks()
    adapter = _StubQueryEmbeddingAdapter(query_vector=_unit_vec_at({0: 1.0}))
    service = AIRetrievalService(embedding_adapter=adapter)

    try:
        result = await service.retrieve_for_question(
            lesson_id=ids["lesson_a_id"],
            question="Giải thích khái niệm chính trong đoạn này?",
            video_position_seconds=60.0,
        )

        # Query embedding generated once with active model/dim
        assert len(adapter.query_calls) == 1
        assert adapter.query_calls[0][0] == "Giải thích khái niệm chính trong đoạn này?"
        assert adapter.query_calls[0][2] == 1536

        # Only Lesson A active v1 chunks passing 0.72 threshold are returned
        assert result.is_out_of_scope is False
        assert result.no_match_answer is None
        returned_ids = [m.chunk_id for m in result.matches]
        assert returned_ids == [ids["chunk_a_nearby_id"], ids["chunk_a_distant_id"]]
        assert ids["chunk_a_low_id"] not in returned_ids
        assert ids["chunk_a_inactive_id"] not in returned_ids
        assert ids["chunk_b_id"] not in returned_ids

        # AISourceOut shape conforms to Spec 08 §4.1
        assert len(result.sources) == 2
        assert result.sources[0].chunk_id == ids["chunk_a_nearby_id"]
        assert result.sources[0].start_time == pytest.approx(60.0)
        assert result.sources[0].end_time == pytest.approx(90.0)
        assert result.sources[0].relevance_score == pytest.approx(0.78, abs=1e-3)
    finally:
        await _cleanup_entities(ids)


@pytest.mark.asyncio
async def test_retrieval_service_no_match_and_empty_lesson_e2e() -> None:
    """E1.03: Below-threshold and unindexed lessons return out-of-scope with empty sources."""
    ids = await _create_two_lessons_with_chunks()
    # Orthogonal vector along dim 50 -> cosine similarity = 0.0 against all Lesson A v1 chunks
    ortho_adapter = _StubQueryEmbeddingAdapter(query_vector=_unit_vec_at({50: 1.0}))
    service = AIRetrievalService(embedding_adapter=ortho_adapter)

    try:
        # Case 1: Indexed lesson, no chunk reaches 0.72
        no_match = await service.retrieve_for_question(
            lesson_id=ids["lesson_a_id"],
            question="Thời tiết hôm nay thế nào?",
            video_position_seconds=90.0,
        )
        assert len(ortho_adapter.query_calls) == 1
        assert no_match.is_out_of_scope is True
        assert no_match.matches == []
        assert no_match.sources == []
        assert no_match.no_match_answer is not None
        assert "01:30" in no_match.no_match_answer

        # Case 2: Lesson with zero indexed chunks -> immediate no-match without embedding call
        empty_result = await service.retrieve_for_question(
            lesson_id=ids["lesson_empty_id"],
            question="Bài này nói về nội dung gì?",
            video_position_seconds=15.0,
        )
        assert len(ortho_adapter.query_calls) == 1  # unchanged; no external call wasted
        assert empty_result.is_out_of_scope is True
        assert empty_result.matches == []
        assert empty_result.sources == []
        assert empty_result.no_match_answer is not None
        assert "00:15" in empty_result.no_match_answer
    finally:
        await _cleanup_entities(ids)


@pytest.mark.asyncio
async def test_retrieval_service_maps_embedding_errors() -> None:
    """E1.01: Embedding provider timeout/errors map to 504/502 AppError."""
    ids = await _create_two_lessons_with_chunks()
    try:
        timeout_service = AIRetrievalService(
            embedding_adapter=_StubQueryEmbeddingAdapter(
                error=EmbeddingError("Gemini Embedding API timed out after 30.0s", retryable=True)
            )
        )
        with pytest.raises(AppError) as timeout_exc:
            await timeout_service.retrieve_for_question(
                lesson_id=ids["lesson_a_id"],
                question="Câu hỏi gây timeout?",
            )
        assert timeout_exc.value.status_code == 504
        assert timeout_exc.value.code == "GATEWAY_TIMEOUT"

        outage_service = AIRetrievalService(
            embedding_adapter=_StubQueryEmbeddingAdapter(
                error=EmbeddingError("Gemini Embedding API returned HTTP 503", retryable=True)
            )
        )
        with pytest.raises(AppError) as outage_exc:
            await outage_service.retrieve_for_question(
                lesson_id=ids["lesson_a_id"],
                question="Câu hỏi khi service lỗi?",
            )
        assert outage_exc.value.status_code == 502
        assert outage_exc.value.code == "BAD_GATEWAY"
    finally:
        await _cleanup_entities(ids)
