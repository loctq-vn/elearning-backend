"""HTTP integration tests for E3.01–E3.03 AI Q&A, chat history, suggestions, and feedback."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.adapters.ai.llm import LLMGenerateResult, LLMProviderError, LLMTimeoutError
from app.core.rate_limit import clear_user_ai_rate_limits
from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import (
    AIFeedback,
    AIQALog,
    AISummary,
    AISummaryLog,
    Category,
    Chapter,
    ChunkEmbedding,
    Course,
    CourseStatus,
    Enrollment,
    Lesson,
    LessonChunk,
    Transcript,
    TranscriptSegment,
    User,
    UserRole,
    Video,
    VideoOverallStatus,
)
from app.db.session import async_session_factory
from app.main import app
from app.modules.ai.router import (
    get_ai_qa_service,
    get_ai_summary_service,
)
from app.modules.ai.service import AIQAService, AISummaryService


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
        # Full chat history (default order=desc: newest first, failed log & other user excluded)
        hist = await ac.get(
            f"/api/lessons/{fx['lesson_paid_id']}/chat-history",
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
        )
        assert hist.status_code == 200, hist.text
        hist_json = hist.json()
        assert hist_json["total"] == 4
        assert hist_json["daily_limit"] >= 1
        assert hist_json["questions_remaining"] == hist_json["daily_limit"] - 2
        assert hist.headers["X-AI-Questions-Remaining"] == str(hist_json["questions_remaining"])
        assert hist.headers["X-AI-Daily-Limit"] == str(hist_json["daily_limit"])

        msgs = hist_json["data"]
        assert [m["role"] for m in msgs] == ["ai", "user", "ai", "user"]
        assert msgs[0]["id"] == str(log2_id)
        assert msgs[0]["sources"] == []
        assert msgs[0]["is_out_of_scope"] is True
        assert "feedback" not in msgs[0]
        assert msgs[1]["content"] == "Base case để làm gì?"
        assert "sources" not in msgs[1]
        assert "is_out_of_scope" not in msgs[1]
        assert "feedback" not in msgs[1]
        assert msgs[2]["id"] == str(log1_id)
        assert msgs[2]["sources"][0]["chunk_id"] == str(fx["chunk_paid_id"])
        assert msgs[2]["is_out_of_scope"] is False
        assert "feedback" not in msgs[2]
        assert msgs[3]["content"] == "Đệ quy là gì?"

        # Explicit order=asc returns oldest first
        hist_asc = await ac.get(
            f"/api/lessons/{fx['lesson_paid_id']}/chat-history",
            params={"order": "asc"},
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
        )
        assert hist_asc.status_code == 200
        assert [m["role"] for m in hist_asc.json()["data"]] == ["user", "ai", "user", "ai"]
        assert hist_asc.json()["data"][1]["id"] == str(log1_id)

        # Odd page_size pagination boundary check (in default desc order -> oldest user msg on page 2)
        page2 = await ac.get(
            f"/api/lessons/{fx['lesson_paid_id']}/chat-history",
            params={"page": 2, "page_size": 3},
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
        )
        assert page2.status_code == 200
        assert page2.json()["total"] == 4
        assert len(page2.json()["data"]) == 1
        assert page2.json()["data"][0]["role"] == "user"
        assert page2.json()["data"][0]["content"] == "Đệ quy là gì?"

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

        # GET /chat-history restores persisted feedback on the AI message
        hist_after = await ac.get(
            f"/api/lessons/{fx['lesson_paid_id']}/chat-history",
            headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
        )
        assert hist_after.status_code == 200
        hist_msgs = hist_after.json()["data"]
        ai_item = next(m for m in hist_msgs if m["id"] == str(msg_id))
        user_item = next(m for m in hist_msgs if m["role"] == "user")
        assert ai_item["feedback"] == "down"
        assert "feedback" not in user_item

    async with async_session_factory() as session:
        stored = (
            await session.execute(select(AIQALog).where(AIQALog.id == msg_id))
        ).scalar_one()
        assert stored.feedback == AIFeedback.DOWN


@pytest.mark.asyncio
async def test_openapi_exposes_all_e3_endpoints() -> None:
    """Ensure OpenAPI schema registers all E3/E4 AI paths, BearerAuth, headers, and errors."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as ac:
        resp = await ac.get("/openapi.json")
        assert resp.status_code == 200
        schema = resp.json()
        paths = schema["paths"]
        assert "/api/lessons/{lesson_id}/ask" in paths
        assert "post" in paths["/api/lessons/{lesson_id}/ask"]
        assert "/api/lessons/{lesson_id}/chat-history" in paths
        assert "get" in paths["/api/lessons/{lesson_id}/chat-history"]
        assert "/api/lessons/{lesson_id}/suggested-questions" in paths
        assert "get" in paths["/api/lessons/{lesson_id}/suggested-questions"]
        assert "/api/ai-messages/{message_id}/feedback" in paths
        assert "post" in paths["/api/ai-messages/{message_id}/feedback"]
        assert "/api/lessons/{lesson_id}/summarize" in paths
        assert "post" in paths["/api/lessons/{lesson_id}/summarize"]

        ask_op = paths["/api/lessons/{lesson_id}/ask"]["post"]
        assert ask_op["security"] == [{"BearerAuth": []}]
        assert "X-AI-Questions-Remaining" in ask_op["responses"]["200"]["headers"]
        assert "429" in ask_op["responses"]
        assert "504" in ask_op["responses"]

        sum_op = paths["/api/lessons/{lesson_id}/summarize"]["post"]
        assert sum_op["security"] == [{"BearerAuth": []}]
        assert "X-AI-Summary-Remaining" in sum_op["responses"]["200"]["headers"]
        assert "X-AI-Summary-Daily-Limit" in sum_op["responses"]["200"]["headers"]
        assert "429" in sum_op["responses"]
        assert "502" in sum_op["responses"]
        assert "504" in sum_op["responses"]


@pytest.mark.asyncio
async def test_ai_unpublished_course_returns_404_and_rate_limit() -> None:
    """Verify 404 NOT_FOUND for draft courses and 429 RATE_LIMITED with Retry-After."""
    fx = await _seed_e3_fixture()
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        cat = Category(id=uuid4(), name=f"Draft Cat {suffix}", slug=f"draft-cat-{suffix}")
        draft_course = Course(
            id=uuid4(),
            title=f"Draft Course {suffix}",
            category_id=cat.id,
            price=0,
            status=CourseStatus.DRAFT,
        )
        draft_chapter = Chapter(
            id=uuid4(), course_id=draft_course.id, title="Draft Ch", order_index=0
        )
        draft_lesson = Lesson(
            id=uuid4(),
            chapter_id=draft_chapter.id,
            course_id=draft_course.id,
            title="Bài nháp",
            order_index=0,
            is_trial_allowed=True,
        )
        draft_video = Video(
            id=uuid4(),
            lesson_id=draft_lesson.id,
            original_filename="draft.mp4",
            file_size_bytes=512,
            mime_type="video/mp4",
            overall_status=VideoOverallStatus.COMPLETED,
        )
        session.add(cat)
        await session.flush()
        session.add(draft_course)
        await session.flush()
        session.add(draft_chapter)
        await session.flush()
        session.add(draft_lesson)
        await session.flush()
        session.add(draft_video)
        await session.commit()

    service = AIQAService(
        embedding_adapter=_StubEmbeddingAdapter(),
        llm_adapter=_StubLLMAdapter(),
    )
    app.dependency_overrides[get_ai_qa_service] = lambda: service
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            for method, url, kwargs in (
                (
                    "POST",
                    f"/api/lessons/{draft_lesson.id}/ask",
                    {"json": {"question": "Bài này nói gì?", "video_position_seconds": 5.0}},
                ),
                ("GET", f"/api/lessons/{draft_lesson.id}/chat-history", {}),
                ("GET", f"/api/lessons/{draft_lesson.id}/suggested-questions", {}),
                ("POST", f"/api/lessons/{draft_lesson.id}/summarize", {"json": {}}),
            ):
                res = await ac.request(
                    method,
                    url,
                    headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                    **kwargs,
                )
                assert res.status_code == 404, (url, res.text)
                assert res.json()["error"]["code"] == "NOT_FOUND"

            # Trigger 429 RATE_LIMITED after 10 requests/minute on /ask
            await clear_user_ai_rate_limits(user_id=fx["enrolled_id"], action="ai_ask")
            for _ in range(10):
                ok = await ac.post(
                    f"/api/lessons/{fx['lesson_paid_id']}/ask",
                    headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                    json={"question": "Đệ quy là gì?", "video_position_seconds": 60.0},
                )
                assert ok.status_code == 200, ok.text

            limited = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"question": "Đệ quy là gì?", "video_position_seconds": 60.0},
            )
            assert limited.status_code == 429
            assert limited.json()["error"]["code"] == "RATE_LIMITED"
            assert int(limited.headers["Retry-After"]) >= 1
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_summarize_endpoint_caching_validation_quota_and_errors() -> None:
    """Contract 08 §5.1: Verify full/chapter summarization, caching, 10/day quota, and errors."""
    fx = await _seed_e3_fixture()
    long_text_part = " ".join(["Đệ quy là kỹ thuật hàm tự gọi lại chính nó trong lập trình Python"] * 12)

    async with async_session_factory() as session:
        # Add segments to lesson_paid (>= 100 words) and short segment to lesson_trial (< 100 words)
        t_paid = (
            await session.execute(
                select(Transcript).where(Transcript.lesson_id == fx["lesson_paid_id"])
            )
        ).scalar_one()
        t_trial = (
            await session.execute(
                select(Transcript).where(Transcript.lesson_id == fx["lesson_trial_id"])
            )
        ).scalar_one()
        lesson_paid = (
            await session.execute(select(Lesson).where(Lesson.id == fx["lesson_paid_id"]))
        ).scalar_one()

        session.add_all(
            [
                TranscriptSegment(
                    id=uuid4(),
                    transcript_id=t_paid.id,
                    segment_index=0,
                    start_time=0.0,
                    end_time=45.0,
                    text=long_text_part,
                ),
                TranscriptSegment(
                    id=uuid4(),
                    transcript_id=t_paid.id,
                    segment_index=1,
                    start_time=45.0,
                    end_time=90.0,
                    text=long_text_part,
                ),
                TranscriptSegment(
                    id=uuid4(),
                    transcript_id=t_trial.id,
                    segment_index=0,
                    start_time=0.0,
                    end_time=15.0,
                    text="Bài giới thiệu ngắn.",
                ),
            ]
        )
        await session.commit()
        chapter_id = lesson_paid.chapter_id

    summary_json = (
        '{"summary": "- Định nghĩa đệ quy [00:00]\\n- Điều kiện dừng [00:45]", '
        '"key_timestamps": [{"label": "Khái niệm đệ quy", "start_time": 0.0, "end_time": 45.0}, '
        '{"label": "Điều kiện dừng", "start_time": 45.0, "end_time": 90.0}]}'
    )
    llm_stub = _StubLLMAdapter(response_text=summary_json)
    summary_service = AISummaryService(llm_adapter=llm_stub)
    app.dependency_overrides[get_ai_summary_service] = lambda: summary_service
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            # 1. Transcript < 100 words -> 400 TRANSCRIPT_TOO_SHORT
            short_res = await ac.post(
                f"/api/lessons/{fx['lesson_trial_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['outsider_token']}"},
                json={"scope": "full"},
            )
            assert short_res.status_code == 400
            assert short_res.json()["error"]["code"] == "TRANSCRIPT_TOO_SHORT"

            # 2. Missing chapter_id when scope=chapter -> 400 VALIDATION_ERROR
            missing_ch = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"scope": "chapter"},
            )
            assert missing_ch.status_code == 400
            assert missing_ch.json()["error"]["code"] == "VALIDATION_ERROR"

            # 3. Unknown chapter_id -> 404 NOT_FOUND
            unknown_ch = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"scope": "chapter", "chapter_id": str(uuid4())},
            )
            assert unknown_ch.status_code == 404
            assert unknown_ch.json()["error"]["code"] == "NOT_FOUND"

            # 3b. Unenrolled student requesting chapter summary containing paid lessons -> 403 NOT_ENROLLED
            outsider_ch = await ac.post(
                f"/api/lessons/{fx['lesson_trial_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['outsider_token']}"},
                json={"scope": "chapter", "chapter_id": str(chapter_id)},
            )
            assert outsider_ch.status_code == 403
            assert outsider_ch.json()["error"]["code"] == "NOT_ENROLLED"

            # 4. First full summary -> 200 ApiResponse, is_cached=False, remaining=9/10
            res1 = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"scope": "full"},
            )
            assert res1.status_code == 200, res1.text
            body1 = res1.json()
            assert body1["message"] == "OK"
            data1 = body1["data"]
            assert data1["is_cached"] is False
            assert "Định nghĩa đệ quy" in data1["summary"]
            assert len(data1["key_timestamps"]) == 2
            assert data1["summaries_remaining"] == 9
            assert data1["daily_limit"] == 10
            assert res1.headers["X-AI-Summary-Remaining"] == "9"
            assert res1.headers["X-AI-Summary-Daily-Limit"] == "10"

            # 5. Second call without force_regenerate (even on fresh service instance) -> is_cached=True, quota unchanged (9)
            fresh_summary_service = AISummaryService(llm_adapter=llm_stub)
            app.dependency_overrides[get_ai_summary_service] = lambda: fresh_summary_service
            res2 = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={},
            )
            assert res2.status_code == 200
            data2 = res2.json()["data"]
            assert data2["is_cached"] is True
            assert data2["summaries_remaining"] == 9

            # 6. Chapter summary succeeds and deducts 1 quota (remaining=8)
            ch_res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"scope": "chapter", "chapter_id": str(chapter_id)},
            )
            assert ch_res.status_code == 200, ch_res.text
            assert ch_res.json()["data"]["is_cached"] is False
            assert ch_res.json()["data"]["summaries_remaining"] == 8

            # 6b. Transcript version bump invalidates cache automatically without force_regenerate (remaining=7)
            async with async_session_factory() as session:
                t_row = (
                    await session.execute(
                        select(Transcript).where(Transcript.lesson_id == fx["lesson_paid_id"])
                    )
                ).scalar_one()
                t_row.version = 2
                await session.commit()

            v2_res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"scope": "full"},
            )
            assert v2_res.status_code == 200, v2_res.text
            assert v2_res.json()["data"]["is_cached"] is False
            assert v2_res.json()["data"]["summaries_remaining"] == 7

            # Verify both transcript_version=1 and transcript_version=2 rows exist in ai_summaries
            # and durable AISummaryLog recorded 3 non-cached generations
            async with async_session_factory() as session:
                cached_rows = (
                    await session.execute(
                        select(AISummary).where(AISummary.lesson_id == fx["lesson_paid_id"])
                    )
                ).scalars().all()
                assert len(cached_rows) == 3
                log_rows = (
                    await session.execute(
                        select(AISummaryLog).where(
                            AISummaryLog.user_id == fx["enrolled_id"],
                            AISummaryLog.is_cached.is_(False),
                        )
                    )
                ).scalars().all()
                assert len(log_rows) == 3

            # 7. LLM timeout & provider error -> 504 AI_TIMEOUT / 502 AI_PROVIDER_ERROR, do NOT deduct quota
            await clear_user_ai_rate_limits(user_id=fx["enrolled_id"], action="ai_summarize")
            timeout_service = AISummaryService(
                llm_adapter=_StubLLMAdapter(error=LLMTimeoutError("Summary timeout"))
            )
            app.dependency_overrides[get_ai_summary_service] = lambda: timeout_service
            timeout_res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"scope": "full", "force_regenerate": True},
            )
            assert timeout_res.status_code == 504
            assert timeout_res.json()["error"]["code"] == "AI_TIMEOUT"

            provider_service = AISummaryService(
                llm_adapter=_StubLLMAdapter(error=LLMProviderError("Provider down", status_code=502))
            )
            app.dependency_overrides[get_ai_summary_service] = lambda: provider_service
            provider_res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"scope": "full", "force_regenerate": True},
            )
            assert provider_res.status_code == 502
            assert provider_res.json()["error"]["code"] == "AI_PROVIDER_ERROR"

            # 8. Exhaust remaining 7 summary calls -> 11th generation returns 429 AI_QUOTA_EXCEEDED
            app.dependency_overrides[get_ai_summary_service] = lambda: AISummaryService(llm_adapter=llm_stub)
            for expected_rem in range(6, -1, -1):
                await clear_user_ai_rate_limits(user_id=fx["enrolled_id"], action="ai_summarize")
                regen = await ac.post(
                    f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                    headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                    json={"scope": "full", "force_regenerate": True},
                )
                assert regen.status_code == 200
                assert regen.json()["data"]["summaries_remaining"] == expected_rem

            await clear_user_ai_rate_limits(user_id=fx["enrolled_id"], action="ai_summarize")
            quota_res = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/summarize",
                headers={"Authorization": f"Bearer {fx['enrolled_token']}"},
                json={"scope": "full", "force_regenerate": True},
            )
            assert quota_res.status_code == 429
            assert quota_res.json()["error"]["code"] == "AI_QUOTA_EXCEEDED"
            assert quota_res.headers["X-AI-Summary-Remaining"] == "0"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_ask_debug_timeout_hook_staging_and_production_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """X-Debug-AI-Timeout simulates 504/delay outside production without consuming daily quota."""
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
            from app.modules.ai import service as ai_service_mod

            monkeypatch.setattr(ai_service_mod.settings, "app_env", "staging")
            res_504 = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={
                    "Authorization": f"Bearer {fx['enrolled_token']}",
                    "X-Debug-AI-Timeout": "504",
                },
                json={"question": "Đệ quy là gì?", "video_position_seconds": 60.0},
            )
            assert res_504.status_code == 504
            assert res_504.json()["error"]["code"] == "AI_TIMEOUT"

            res_delay = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={
                    "Authorization": f"Bearer {fx['enrolled_token']}",
                    "X-Debug-AI-Timeout": "delay:0.05",
                },
                json={"question": "Đệ quy là gì?", "video_position_seconds": 60.0},
            )
            assert res_delay.status_code == 200
            # First real ask after 504 -> only 1 quota used
            assert res_delay.json()["data"]["questions_remaining"] == res_delay.json()["data"]["daily_limit"] - 1

            # Production ignores the debug header completely
            monkeypatch.setattr(ai_service_mod.settings, "app_env", "production")
            res_prod = await ac.post(
                f"/api/lessons/{fx['lesson_paid_id']}/ask",
                headers={
                    "Authorization": f"Bearer {fx['enrolled_token']}",
                    "X-Debug-AI-Timeout": "504",
                },
                json={"question": "Đệ quy là gì?", "video_position_seconds": 60.0},
            )
            assert res_prod.status_code == 200
    finally:
        app.dependency_overrides.clear()
