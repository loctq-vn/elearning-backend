"""Tests for D3.01 Transcript Chunking & D3.02 Embedding Adapter (Spec 09 §3.3, §7, Spec 11 §6–7)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from itertools import pairwise
from uuid import uuid4

import httpx
import pytest

from app.adapters.ai.embeddings import (
    EmbeddingConfigurationError,
    EmbeddingError,
    GeminiEmbeddingAdapter,
    OpenAIEmbeddingAdapter,
    create_embedding_adapter,
)
from app.adapters.ai.gemini_keys import GeminiKeyPool
from app.core.config import Settings
from app.db.models.schema import (
    Category,
    Chapter,
    Course,
    CourseStatus,
    Lesson,
    Transcript,
    User,
    UserRole,
)
from app.db.session import async_session_factory
from app.modules.ai.chunker import (
    ChunkCandidate,
    ChunkConfig,
    chunk_transcript_segments,
    count_tokens,
)
from app.modules.ai.repository import AIRepository, ChunkEmbeddingInput


@dataclass(slots=True)
class _DummySeg:
    start_time: float
    end_time: float
    text: str


def test_chunker_empty_and_single_chunk() -> None:
    assert chunk_transcript_segments([]) == []
    assert chunk_transcript_segments([_DummySeg(0.0, 1.0, "   ")]) == []

    segs = [
        _DummySeg(0.0, 2.5, "Xin chào các bạn đến với bài học hôm nay."),
        _DummySeg(2.5, 6.0, "Chúng ta sẽ tìm hiểu về lập trình Python cơ bản."),
    ]
    chunks = chunk_transcript_segments(segs)
    assert len(chunks) == 1
    assert chunks[0].chunk_index == 0
    assert chunks[0].start_time == 0.0
    assert chunks[0].end_time == 6.0
    assert chunks[0].token_count <= 500
    assert "Xin chào" in chunks[0].text
    assert "Python cơ bản" in chunks[0].text


def test_chunker_respects_token_limit_and_overlap() -> None:
    # Build ~1200+ tokens across realistic 15-20 token subtitle segments
    segs = [
        _DummySeg(
            start_time=float(i * 4),
            end_time=float(i * 4 + 3.8),
            text=f"Đoạn giảng số {i}: kiến trúc hệ thống backend sử dụng FastAPI và PostgreSQL.",
        )
        for i in range(60)
    ]
    cfg = ChunkConfig(chunk_size_tokens=500, chunk_overlap_tokens=90, chunk_config_version="c1")
    chunks = chunk_transcript_segments(segs, cfg)

    assert len(chunks) >= 3
    for idx, chunk in enumerate(chunks):
        assert chunk.chunk_index == idx
        assert 0 < chunk.token_count <= 500
        assert chunk.start_time >= 0.0
        assert chunk.end_time >= chunk.start_time

    # Verify consecutive chunks share overlapping trailing text (~80-100 tokens)
    for prev_chunk, next_chunk in pairwise(chunks):
        prev_words = prev_chunk.text.split()
        overlap_found = False
        for k in range(len(prev_words), 0, -1):
            suffix = " ".join(prev_words[-k:])
            if next_chunk.text.startswith(suffix):
                overlap_tokens = count_tokens(suffix)
                assert 60 <= overlap_tokens <= 100
                overlap_found = True
                break
        assert overlap_found, "Expected trailing overlap prefix in next chunk"


def test_chunker_splits_oversized_segment_without_breaking_words() -> None:
    sentence = "Hệ thống truy xuất ngữ nghĩa giúp tìm đúng đoạn bài giảng liên quan. "
    long_text = (sentence * 60).strip()  # well above 500 tokens in a single segment
    segs = [_DummySeg(start_time=10.0, end_time=130.0, text=long_text)]

    cfg = ChunkConfig(chunk_size_tokens=200, chunk_overlap_tokens=40, chunk_config_version="c1")
    chunks = chunk_transcript_segments(segs, cfg)

    assert len(chunks) >= 3
    for chunk in chunks:
        assert chunk.token_count <= 200
        assert chunk.start_time >= 10.0
        assert chunk.end_time <= 130.0
        assert chunk.end_time >= chunk.start_time
        # No broken words: every chunk starts with a valid word from the source
        assert not chunk.text.startswith((".", ","))


@pytest.mark.asyncio
async def test_embedding_adapter_batching_and_error_mapping() -> None:
    requests_seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests_seen.append(body)
        inputs = body["input"]
        # Return in reverse order to verify index sorting
        data = [
            {"index": i, "embedding": [float(i + 1)] * 8}
            for i in reversed(range(len(inputs)))
        ]
        return httpx.Response(200, json={"data": data})

    cfg = Settings(openai_api_key="test-key", embedding_model="text-embedding-3-small", embedding_dim=8)
    adapter = OpenAIEmbeddingAdapter(
        config=cfg,
        batch_size=2,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    vectors = await adapter.embed_texts(["chunk zero", "chunk one", "chunk two"])
    assert len(requests_seen) == 2
    assert len(vectors) == 3
    assert vectors[0] == [1.0] * 8
    assert vectors[1] == [2.0] * 8
    assert vectors[2] == [1.0] * 8

    # Missing API key raises non-retryable configuration error
    no_key_adapter = OpenAIEmbeddingAdapter(config=Settings(_env_file=None, openai_api_key=""))
    with pytest.raises(EmbeddingConfigurationError) as exc_info:
        await no_key_adapter.embed_query("câu hỏi mẫu")
    assert exc_info.value.retryable is False

    # HTTP 429 raises retryable EmbeddingError
    rate_limit_adapter = OpenAIEmbeddingAdapter(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(429, text="rate limit"))
        ),
    )
    with pytest.raises(EmbeddingError) as rl_exc:
        await rate_limit_adapter.embed_query("câu hỏi mẫu")
    assert rl_exc.value.retryable is True


@pytest.mark.asyncio
async def test_gemini_embedding_adapter_key_failover_and_normalization() -> None:
    calls: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key", "")
        body = json.loads(request.content.decode("utf-8"))
        calls.append((request.url.path, key, body))

        if key == "key-1":
            return httpx.Response(429, headers={"Retry-After": "15"}, text="quota exhausted")

        if request.url.path.endswith(":batchEmbedContents"):
            reqs = body["requests"]
            return httpx.Response(
                200,
                json={"embeddings": [{"values": [3.0, 4.0, 0.0, 0.0]} for _ in reqs]},
            )
        return httpx.Response(200, json={"embedding": {"values": [0.0, 3.0, 4.0, 0.0]}})

    cfg = Settings(
        _env_file=None,
        embedding_provider="gemini",
        embedding_model="gemini-embedding-2",
        embedding_dim=4,
        gemini_api_key_1="key-1",
        gemini_api_key_2="key-2",
        gemini_api_key_3="key-3",
    )
    assert isinstance(create_embedding_adapter(cfg), GeminiEmbeddingAdapter)

    pool = GeminiKeyPool(cfg.resolved_gemini_api_keys)
    adapter = GeminiEmbeddingAdapter(
        config=cfg,
        key_pool=pool,
        batch_size=2,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    # First call hits 429 on key-1, puts key-1 in cooldown, and succeeds immediately on key-2
    doc_vecs = await adapter.embed_texts(["Đoạn 1", "Đoạn 2", "Đoạn 3"])
    assert len(doc_vecs) == 3
    # [3, 4, 0, 0] L2-normalized -> [0.6, 0.8, 0, 0]
    assert pytest.approx(doc_vecs[0], abs=1e-6) == [0.6, 0.8, 0.0, 0.0]
    # Verify taskType RETRIEVAL_DOCUMENT and outputDimensionality=4
    batch_calls = [c for c in calls if c[0].endswith(":batchEmbedContents") and c[1] != "key-1"]
    assert batch_calls[0][2]["requests"][0]["taskType"] == "RETRIEVAL_DOCUMENT"  # type: ignore[index]
    assert batch_calls[0][2]["requests"][0]["outputDimensionality"] == 4  # type: ignore[index]

    # Query call skips cooling-down key-1 and uses RETRIEVAL_QUERY
    q_vec = await adapter.embed_query("câu hỏi kiểm thử")
    assert pytest.approx(q_vec, abs=1e-6) == [0.0, 0.6, 0.8, 0.0]
    assert calls[-1][1] in {"key-2", "key-3"}
    assert calls[-1][2]["taskType"] == "RETRIEVAL_QUERY"

    # Missing keys raises non-retryable configuration error
    empty_adapter = GeminiEmbeddingAdapter(
        config=Settings(_env_file=None, gemini_api_key=""),
        api_keys=[],
    )
    with pytest.raises(EmbeddingConfigurationError) as cfg_exc:
        await empty_adapter.embed_query("test")
    assert cfg_exc.value.retryable is False

    # 403 permission/billing error on key-1 rotates to key-2 without aborting
    perm_calls: list[str] = []

    def perm_handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key", "")
        perm_calls.append(key)
        if key == "key-unbilled":
            return httpx.Response(403, text='{"error":{"status":"PERMISSION_DENIED"}}')
        return httpx.Response(200, json={"embedding": {"values": [0.0, 0.6, 0.8, 0.0]}})

    perm_cfg = Settings(
        _env_file=None,
        embedding_dim=4,
        gemini_api_key_1="key-unbilled",
        gemini_api_key_2="key-valid",
    )
    perm_adapter = GeminiEmbeddingAdapter(
        config=perm_cfg,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(perm_handler)),
    )
    vec = await perm_adapter.embed_query("test 403 failover")
    assert pytest.approx(vec, abs=1e-6) == [0.0, 0.6, 0.8, 0.0]
    assert perm_calls == ["key-unbilled", "key-valid"]


@pytest.mark.asyncio
async def test_ai_repository_runtime_config_and_idempotent_upserts() -> None:
    suffix = uuid4().hex[:8]
    created_ids: dict[str, object] = {}

    try:
        async with async_session_factory() as session:
            user = User(
                id=uuid4(),
                full_name="Chunk Repo Tester",
                email=f"chunk_repo_{suffix}@example.com",
                password_hash="fakehash",
                role=UserRole.ADMIN,
            )
            cat = Category(id=uuid4(), name=f"AI Cat {suffix}", slug=f"ai-cat-{suffix}")
            course = Course(
                id=uuid4(),
                title=f"AI Course {suffix}",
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
                title="Lesson 1",
                order_index=0,
            )
            transcript = Transcript(
                id=uuid4(),
                lesson_id=lesson.id,
                language="vi",
                version=1,
            )
            session.add(user)
            session.add(cat)
            await session.flush()
            session.add(course)
            await session.flush()
            session.add(chapter)
            await session.flush()
            session.add(lesson)
            await session.flush()
            session.add(transcript)
            await session.commit()
            created_ids = {"user": user.id, "cat": cat.id, "course": course.id}

        async with async_session_factory() as session:
            repo = AIRepository(session)
            runtime_cfg = await repo.get_runtime_config()
            assert runtime_cfg.chunk_size_tokens == 500
            assert 80 <= runtime_cfg.chunk_overlap_tokens <= 100
            assert runtime_cfg.chunk_config_version == "c1"
            assert runtime_cfg.embedding_active_version == "v1"
            assert runtime_cfg.embedding_dim == 1536

            candidates = [
                ChunkCandidate(chunk_index=0, text="Nội dung chunk 0", start_time=0.0, end_time=5.0, token_count=5),
                ChunkCandidate(chunk_index=1, text="Nội dung chunk 1", start_time=4.0, end_time=10.0, token_count=5),
            ]
            rows_first = await repo.upsert_lesson_chunks(
                lesson_id=lesson.id,
                transcript_id=transcript.id,
                transcript_version=1,
                chunk_config_version="c1",
                chunks=candidates,
                initial_is_active=False,
            )
            # Re-run upsert idempotently
            rows_second = await repo.upsert_lesson_chunks(
                lesson_id=lesson.id,
                transcript_id=transcript.id,
                transcript_version=1,
                chunk_config_version="c1",
                chunks=candidates,
                initial_is_active=False,
            )
            assert [r.id for r in rows_first] == [r.id for r in rows_second]

            vec_a = [0.1] + [0.0] * 1535
            vec_b = [0.0, 0.1] + [0.0] * 1534
            await repo.upsert_chunk_embeddings(
                [
                    ChunkEmbeddingInput(
                        chunk_id=rows_second[0].id,
                        embedding=vec_a,
                        embedding_model="text-embedding-3-small",
                        embedding_version="v1",
                        embedding_dim=1536,
                    ),
                    ChunkEmbeddingInput(
                        chunk_id=rows_second[1].id,
                        embedding=vec_b,
                        embedding_model="text-embedding-3-small",
                        embedding_version="v1",
                        embedding_dim=1536,
                    ),
                ]
            )
            # Idempotent re-upsert
            await repo.upsert_chunk_embeddings(
                [
                    ChunkEmbeddingInput(
                        chunk_id=rows_second[0].id,
                        embedding=vec_a,
                        embedding_model="text-embedding-3-small",
                        embedding_version="v1",
                        embedding_dim=1536,
                    )
                ]
            )
            embedded_ids = await repo.get_embedded_chunk_ids([r.id for r in rows_second], "v1")
            assert embedded_ids == {rows_second[0].id, rows_second[1].id}
            await session.commit()
    finally:
        if created_ids:
            async with async_session_factory() as session:
                for cls, pk in (
                    (Course, created_ids["course"]),
                    (Category, created_ids["cat"]),
                    (User, created_ids["user"]),
                ):
                    obj = await session.get(cls, pk)
                    if obj is not None:
                        await session.delete(obj)
                await session.commit()
