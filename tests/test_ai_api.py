"""HTTP integration tests for E3.01–E3.03 AI Q&A, chat history, suggestions, and feedback."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.adapters.ai.llm import LLMGenerateResult, LLMTimeoutError
from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import (
    AIFeedback,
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
from app.main import app
from app.modules.ai.router import get_ai_qa_service
from app.modules.ai.service import AIQAService


def _unit_vec_at(dim_scores: dict[int, float], dim: int = 1536) -> list[float]:
    vec = [0.0] * dim
    for idx, val in dim_scores.items():
        vec[idx] = val
    norm = math.sqrt(sum(v * v for v in vec))
    assert norm > 0.0
    return [v / norm for v in vec]


class _StubEmbeddingAdapter:
    def __init__(self, query_vector: list[float] | None = None) -> None:
        self.query_vector = query_vector or _unit_vec_at({0: 1.0})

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
        return self.query_vector


class _StubLLMAdapter:
    def __init__(
        self,
        response_text: str = "Hàm đệ quy tự gọi lại chính nó và cần điều kiện dừng [01:00].",
        *,
        error: Exception | None = None,
    ) -> None:
        self.response_text = response_text
        self.error = error

    async def generate_answer(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        primary_model: str | None = None,
        fallback_model: str | None = None,
    ) -> LLMGenerateResult:
        if self.error is not None:
            raise self.error
        return LLMGenerateResult(
            text=self.response_text,
            model="gemini-3.5-flash-lite",
            latency_ms=100,
            used_fallback=False,
        )


async def _seed_e3_fixture() -> dict[str, object]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        enrolled_student = User(
            id=uuid4(),
            full_name="Enrolled Student",
            email=f"e3_enrolled_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=UserRole.STUDENT,
            is_verified=True,
            is_locked=False,
        )
        other_enrolled = User(
            id=uuid4(),
            full_name="Other Enrolled Student",
            email=f"e3_other_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=UserRole.STUDENT,
            is_verified=True,
            is_locked=False,
        )
        outsider_student = User(
            id=uuid4(),
            full_name="Outsider Student",
            email=f"e3_outsider_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=UserRole.STUDENT,
            is_verified=True,
            is_locked=False,
        )
        locked_student = User(
            id=uuid4(),
            full_name="Locked Student",
            email=f"e3_locked_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=UserRole.STUDENT,
            is_verified=True,
            is_locked=True,
        )
        cat = Category(id=uuid4(), name=f"E3 Cat {suffix}", slug=f"e3-cat-{suffix}")
        course = Course(
            id=uuid4(),
            title=f"E3 Course {suffix}",
            category_id=cat.id,
            price=299000,
            status=CourseStatus.PUBLISHED,
        )
        chapter = Chapter(id=uuid4(), course_id=course.id, title="Chương 1", order_index=0)
        lesson_paid = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài 3: Đệ quy trong Python",
            order_index=0,
            is_trial_allowed=False,
        )
        lesson_trial = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài 1: Giới thiệu khóa học",
            order_index=1,
            is_trial_allowed=True,
        )
        lesson_processing = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài 4: Đang xử lý",
            order_index=2,
            is_trial_allowed=True,
        )
        video_paid = Video(
            id=uuid4(),
            lesson_id=lesson_paid.id,
            original_filename="lesson3.mp4",
            file_size_bytes=1024,
            mime_type="video/mp4",
            overall_status=VideoOverallStatus.COMPLETED,
        )
        video_trial = Video(
            id=uuid4(),
            lesson_id=lesson_trial.id,
            original_filename="lesson1.mp4",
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
        enrollment_1 = Enrollment(
            id=uuid4(), user_id=enrolled_student.id, course_id=course.id, source="paid"
        )
        enrollment_2 = Enrollment(
            id=uuid4(), user_id=other_enrolled.id, course_id=course.id, source="paid"
        )
        transcript_paid = Transcript(
            id=uuid4(),
            lesson_id=lesson_paid.id,
            video_id=video_paid.id,
            language="vi",
            version=1,
        )
        transcript_trial = Transcript(
            id=uuid4(),
            lesson_id=lesson_trial.id,
            video_id=video_trial.id,
            language="vi",
            version=1,
        )

        def vec_with_sim(sim: float, ortho_idx: int) -> list[float]:
            sin_val = math.sqrt(max(0.0, 1.0 - sim * sim))
            return _unit_vec_at({0: sim, ortho_idx: sin_val})

        chunk_paid = LessonChunk(
            id=uuid4(),
            lesson_id=lesson_paid.id,
            transcript_id=transcript_paid.id,
            transcript_version=1,
            chunk_index=0,
            text="Đệ quy là kỹ thuật hàm tự gọi lại chính nó với điều kiện dừng rõ ràng.",
            start_time=60.0,
            end_time=95.0,
            chunk_config_version="c1",
            is_active=True,
        )
        chunk_trial = LessonChunk(
            id=uuid4(),
            lesson_id=lesson_trial.id,
            transcript_id=transcript_trial.id,
            transcript_version=1,
            chunk_index=0,
            text="Khóa học hướng dẫn tư duy giải thuật từ cơ bản tới nâng cao.",
            start_time=10.0,
            end_time=45.0,
            chunk_config_version="c1",
            is_active=True,
        )
        emb_paid = ChunkEmbedding(
            id=uuid4(),
            chunk_id=chunk_paid.id,
            embedding=vec_with_sim(0.88, 1),
            embedding_model="gemini-embedding-2",
            embedding_version="v1",
            embedding_dim=1536,
        )
        emb_trial = ChunkEmbedding(
            id=uuid4(),
            chunk_id=chunk_trial.id,
            embedding=vec_with_sim(0.85, 2),
            embedding_model="gemini-embedding-2",
            embedding_version="v1",
            embedding_dim=1536,
        )

        session.add_all([enrolled_student, other_enrolled, outsider_student, locked_student, cat])
        await session.flush()
        session.add(course)
        await session.flush()
        session.add(chapter)
        await session.flush()
        session.add_all([lesson_paid, lesson_trial, lesson_processing])
        await session.flush()
        session.add_all([video_paid, video_trial, video_processing, enrollment_1, enrollment_2])
        await session.flush()
        session.add_all([transcript_paid, transcript_trial])
        await session.flush()
        session.add_all([chunk_paid, chunk_trial])
        await session.flush()
        session.add_all([emb_paid, emb_trial])
        await session.commit()

        return {
            "enrolled_id": enrolled_student.id,
            "enrolled_token": create_access_token(enrolled_student.id),
            "other_enrolled_id": other_enrolled.id,
            "other_enrolled_token": create_access_token(other_enrolled.id),
            "outsider_token": create_access_token(outsider_student.id),
            "locked_token": create_access_token(locked_student.id),
            "lesson_paid_id": lesson_paid.id,
            "lesson_trial_id": lesson_trial.id,
            "lesson_processing_id": lesson_processing.id,
            "chunk_paid_id": chunk_paid.id,
        }


@pytest.mark.asyncio
async def test_ask_ai_endpoint_success_out_of_scope_and_headers() -> None:
    """E3.01: POST /api/lessons/{id}/ask returns Contract 08 §4.1 payload and quota headers."""
    fx = await _seed_e3_fixture()
    service = AIQAService(
        embedding_adapter=_StubEmbeddingAdapter(query_vector=_unit_vec_at({0: 1.0})),
        llm_adapter=_StubLLMAdapter(),
    )
    app.dependency_overrides[get_ai_qa_service] = lambda: service
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            # In-scope question
            res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"question": "Đệ quy là gì?", "video_position_seconds": 65.0},
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["message"] == "OK"
            data = body["data"]
            assert data["is_out_of_scope"] is False
            assert len(data["sources"]) == 1
            assert data["sources"][0]["chunk_id"] == str(fx["chunk_paid_id"])
            assert data["daily_limit"] >= 1
            assert data["questions_remaining"] == data["daily_limit"] - 1
            assert res.headers["X-AI-Questions-Remaining"] == str(data["questions_remaining"])
            assert res.headers["X-AI-Daily-Limit"] == str(data["daily_limit"])

            # Trial lesson accessible by non-enrolled student
            trial_res = await ac.post(
                f"/api/lessons/{fx['lesson_trial_id']}/ask",
                headers={"Authorization": f"Bearer {fx['outsider_token']}"},
                json={"question": "Khóa học này dạy gì?", "video_position_seconds": 12.0},
            )
            assert trial_res.status_code == 200, trial_res.text

            # Out-of-scope via orthogonal query vector -> still 200 and consumes quota
            service_oos = AIQAService(
                embedding_adapter=_StubEmbeddingAdapter(query_vector=_unit_vec_at({50: 1.0})),
                llm_adapter=_StubLLMAdapter(),
            )
            app.dependency_overrides[get_ai_qa_service] = lambda: service_oos
            oos_res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"question": "Giá Bitcoin hôm nay là bao nhiêu?", "video_position_seconds": 70.0},
            )
            assert oos_res.status_code == 200, oos_res.text
            oos_data = oos_res.json()["data"]
            assert oos_data["is_out_of_scope"] is True
            assert oos_data["sources"] == []
            assert oos_data["questions_remaining"] == data["questions_remaining"] - 1
            assert oos_res.headers["X-AI-Questions-Remaining"] == str(
                oos_data["questions_remaining"]
            )
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_ask_ai_endpoint_errors_and_quota_exceeded() -> None:
    """E3.01: Verify 400, 401, 403, 404, 422, 429, and 504 error contracts."""
    fx = await _seed_e3_fixture()
    service = AIQAService(
        embedding_adapter=_StubEmbeddingAdapter(),
        llm_adapter=_StubLLMAdapter(),
    )
    app.dependency_overrides[get_ai_qa_service] = lambda: service
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            # 401 without token
            unauth = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                json={"question": "Đệ quy là gì?", "video_position_seconds": 10.0},
            )
            assert unauth.status_code == 401
            assert unauth.json()["error"]["code"] == "UNAUTHORIZED"

            # 403 locked user
            locked = await ac.post(
                f"/api/lessons/{fx['lesson_trial_id']}/ask",
                headers={"Authorization": f"Bearer {fx['locked_token']}"},
                json={"question": "Khóa học này dạy gì?", "video_position_seconds": 10.0},
            )
            assert locked.status_code == 403

            # 400 QUESTION_TOO_SHORT
            short_res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"question": "  abc ", "video_position_seconds": 10.0},
            )
            assert short_res.status_code == 400
            assert short_res.json()["error"]["code"] == "QUESTION_TOO_SHORT"

            # 403 NOT_ENROLLED
            not_enrolled = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={"Authorization": f"Bearer {fx['outsider_token']}"},
                json={"question": "Đệ quy là gì?", "video_position_seconds": 10.0},
            )
            assert not_enrolled.status_code == 403
            assert not_enrolled.json()["error"]["code"] == "NOT_ENROLLED"

            # 404 NOT_FOUND
            not_found = await ac.post(
                f"/api/lessons/{uuid4()}/ask",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"question": "Đệ quy là gì?", "video_position_seconds": 10.0},
            )
            assert not_found.status_code == 404
            assert not_found.json()["error"]["code"] == "NOT_FOUND"

            # 422 VIDEO_NOT_READY
            not_ready = await ac.post(
                f"/api/lessons/{fx['lesson_processing_id']}/ask",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"question": "Bài này nói về gì?", "video_position_seconds": 10.0},
            )
            assert not_ready.status_code == 422
            assert not_ready.json()["error"]["code"] == "VIDEO_NOT_READY"

            # 504 AI_TIMEOUT
            timeout_service = AIQAService(
                embedding_adapter=_StubEmbeddingAdapter(),
                llm_adapter=_StubLLMAdapter(error=LLMTimeoutError("Request timed out")),
            )
            app.dependency_overrides[get_ai_qa_service] = lambda: timeout_service
            timeout_res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"question": "Đệ quy là gì?", "video_position_seconds": 65.0},
            )
            assert timeout_res.status_code == 504
            assert timeout_res.json()["error"]["code"] == "AI_TIMEOUT"

            # 429 AI_QUOTA_EXCEEDED after filling daily quota
            async with async_session_factory() as session:
                now = datetime.now(timezone.utc)
                for idx in range(50):
                    session.add(
                        AIQALog(
                            id=uuid4(),
                            user_id=fx["enrolled_id"],
                            lesson_id=fx["lesson_paid_id"],
                            question=f"Câu hỏi thứ {idx}",
                            answer="Câu trả lời mẫu",
                            sources=[],
                            feedback=AIFeedback.NONE,
                            created_at=now,
                        )
                    )
                await session.commit()

            app.dependency_overrides[get_ai_qa_service] = lambda: service
            quota_res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"question": "Hỏi thêm câu nữa?", "video_position_seconds": 65.0},
            )
            assert quota_res.status_code == 429
            assert quota_res.json()["error"]["code"] == "AI_QUOTA_EXCEEDED"
            assert quota_res.headers["X-AI-Questions-Remaining"] == "0"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_chat_history_and_suggested_questions() -> None:
    """E3.02: Chat history returns chronological user/ai turns, pagination, and suggested chips."""
    fx = await _seed_e3_fixture()
    t0 = datetime.now(timezone.utc) - timedelta(minutes=10)
    log1_id = uuid4()
    log2_id = uuid4()

    async with async_session_factory() as session:
        # Two completed logs for enrolled_student, one failed log (answer=None), one for other_enrolled
        session.add_all(
            [
                AIQALog(
                    id=log1_id,
                    user_id=fx["enrolled_id"],
                    lesson_id=fx["lesson_paid_id"],
                    question="Đệ quy là gì?",
                    answer="Đệ quy là hàm tự gọi lại chính nó.",
                    sources=[
                        {
                            "chunk_id": str(fx["chunk_paid_id"]),
                            "text": "Đệ quy là kỹ thuật...",
                            "start_time": 60.0,
                            "end_time": 95.0,
                            "relevance_score": 0.88,
                        }
                    ],
                    feedback=AIFeedback.NONE,
                    created_at=t0,
                ),
                AIQALog(
                    id=uuid4(),
                    user_id=fx["enrolled_id"],
                    lesson_id=fx["lesson_paid_id"],
                    question="Câu hỏi bị timeout?",
                    answer=None,
                    sources=None,
                    feedback=AIFeedback.NONE,
                    created_at=t0 + timedelta(minutes=1),
                ),
                AIQALog(
                    id=log2_id,
                    user_id=fx["enrolled_id"],
                    lesson_id=fx["lesson_paid_id"],
                    question="Base case để làm gì?",
                    answer="Giúp dừng đệ quy.",
                    sources=[],
                    feedback=AIFeedback.NONE,
                    created_at=t0 + timedelta(minutes=2),
                ),
                AIQALog(
                    id=uuid4(),
                    user_id=fx["other_enrolled_id"],
                    lesson_id=fx["lesson_paid_id"],
                    question="Câu hỏi của học viên khác",
                    answer="Trả lời riêng",
                    sources=[],
                    feedback=AIFeedback.NONE,
                    created_at=t0 + timedelta(minutes=3),
                ),
            ]
        )
        await session.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as ac:
        # Full chat history (failed log excluded, other user's log excluded)
        hist = await ac.get(
            f"/api/lessons/{fx['lesson_paid_id']}/chat-history",
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
        )
        assert hist.status_code == 200, hist.text
        hist_json = hist.json()
        assert hist_json["total"] == 4
        msgs = hist_json["data"]
        assert [m["role"] for m in msgs] == ["user", "ai", "user", "ai"]
        assert msgs[0]["content"] == "Đệ quy là gì?"
        assert "sources" not in msgs[0]
        assert msgs[1]["id"] == str(log1_id)
        assert msgs[1]["sources"][0]["chunk_id"] == str(fx["chunk_paid_id"])
        assert msgs[2]["content"] == "Base case để làm gì?"
        assert msgs[3]["id"] == str(log2_id)
        assert msgs[3]["sources"] == []

        # Odd page_size pagination boundary check
        page2 = await ac.get(
            f"/api/lessons/{fx['lesson_paid_id']}/chat-history",
            params={"page": 2, "page_size": 3},
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
        )
        assert page2.status_code == 200
        assert page2.json()["total"] == 4
        assert len(page2.json()["data"]) == 1
        assert page2.json()["data"][0]["id"] == str(log2_id)
        assert page2.json()["data"][0]["role"] == "ai"

        # Non-enrolled forbidden
        forbidden_hist = await ac.get(
            f"/api/lessons/{fx['lesson_paid_id']}/chat-history",
            headers={"Authorization": f"Bearer {fx['outsider_token']}"},
        )
        assert forbidden_hist.status_code == 403
        assert forbidden_hist.json()["error"]["code"] == "NOT_ENROLLED"

        # Suggested questions
        sugg = await ac.get(
            f"/api/lessons/{fx['lesson_paid_id']}/suggested-questions",
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
        )
        assert sugg.status_code == 200, sugg.text
        chips = sugg.json()["data"]
        assert 3 <= len(chips) <= 4
        assert all(isinstance(item, str) and item.strip() for item in chips)
        assert any("Đệ quy trong Python" in item for item in chips)

        # Suggested questions forbidden if not enrolled on paid lesson
        forbidden_sugg = await ac.get(
            f"/api/lessons/{fx['lesson_paid_id']}/suggested-questions",
            headers={"Authorization": f"Bearer {fx['outsider_token']}"},
        )
        assert forbidden_sugg.status_code == 403
        assert forbidden_sugg.json()["error"]["code"] == "NOT_ENROLLED"


@pytest.mark.asyncio
async def test_ai_feedback_endpoint_and_ownership() -> None:
    """E3.03: POST /api/ai-messages/{id}/feedback persists feedback and enforces ownership."""
    fx = await _seed_e3_fixture()
    msg_id = uuid4()
    async with async_session_factory() as session:
        session.add(
            AIQALog(
                id=msg_id,
                user_id=fx["enrolled_id"],
                lesson_id=fx["lesson_paid_id"],
                question="Đệ quy cần gì?",
                answer="Cần điều kiện dừng.",
                sources=[],
                feedback=AIFeedback.NONE,
            )
        )
        await session.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as ac:
        # Thumbs up
        up_res = await ac.post(
            f"/api/ai-messages/{msg_id}/feedback",
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
            json={"feedback": "up"},
        )
        assert up_res.status_code == 200, up_res.text
        assert up_res.json() == {
            "message_id": str(msg_id),
            "feedback": "up",
            "message": "Cảm ơn phản hồi của bạn.",
        }

        # Switch to thumbs down
        down_res = await ac.post(
            f"/api/ai-messages/{msg_id}/feedback",
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
            json={"feedback": "down"},
        )
        assert down_res.status_code == 200
        assert down_res.json()["feedback"] == "down"

        # Invalid enum value -> 400 VALIDATION_ERROR
        bad_res = await ac.post(
            f"/api/ai-messages/{msg_id}/feedback",
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
            json={"feedback": "none"},
        )
        assert bad_res.status_code == 400
        assert bad_res.json()["error"]["code"] == "VALIDATION_ERROR"

        # Another student cannot give feedback on someone else's message -> 404 NOT_FOUND
        other_res = await ac.post(
            f"/api/ai-messages/{msg_id}/feedback",
            headers={"Authorization": f"Bearer {fx['other_enrolled_token']}"},
            json={"feedback": "up"},
        )
        assert other_res.status_code == 404
        assert other_res.json()["error"]["code"] == "NOT_FOUND"

        # Missing message_id -> 404 NOT_FOUND
        missing_res = await ac.post(
            f"/api/ai-messages/{uuid4()}/feedback",
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
            json={"feedback": "up"},
        )
        assert missing_res.status_code == 404

    async with async_session_factory() as session:
        stored = (
            await session.execute(select(AIQALog).where(AIQALog.id == msg_id))
        ).scalar_one()
        assert stored.feedback == AIFeedback.DOWN


@pytest.mark.asyncio
async def test_openapi_exposes_all_e3_endpoints() -> None:
    """Ensure OpenAPI schema registers all E3.01–E3.03 paths."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as ac:
        resp = await ac.get("/openapi.json")
        assert resp.status_code == 200
        paths = resp.json()["paths"]
        assert "/api/lessons/{lesson_id}/ask" in paths
        assert "post" in paths["/api/lessons/{lesson_id}/ask"]
        assert "/api/lessons/{lesson_id}/chat-history" in paths
        assert "get" in paths["/api/lessons/{lesson_id}/chat-history"]
        assert "/api/lessons/{lesson_id}/suggested-questions" in paths
        assert "get" in paths["/api/lessons/{lesson_id}/suggested-questions"]
        assert "/api/ai-messages/{message_id}/feedback" in paths
        assert "post" in paths["/api/ai-messages/{message_id}/feedback"]
