"""Integration tests for Exams, In-Video Quizzes, and Grading (F1.02–F1.04)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select

from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import (
    AttemptAnswer,
    Category,
    Chapter,
    ChunkEmbedding,
    Course,
    CourseStatus,
    Enrollment,
    ExerciseAttempt,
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
from app.modules.exams.router import get_embedding_provider


def _unit_vec(index: int, dim: int = 1536) -> list[float]:
    vec = [0.0] * dim
    vec[index] = 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec]


class _StubEmbeddingProvider:
    def __init__(self, vector: list[float]) -> None:
        self.vector = vector
        self.calls = 0

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[list[float]]:
        return [self.vector for _ in texts]

    async def embed_query(
        self,
        text: str,
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[float]:
        self.calls += 1
        return self.vector


async def _create_user(role: UserRole) -> tuple[User, str]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        user = User(
            id=uuid4(),
            full_name=f"User Ex {suffix}",
            email=f"user_ex_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=role,
            is_verified=True,
            is_locked=False,
        )
        session.add(user)
        await session.commit()
        return user, create_access_token(user.id)


async def _setup_lesson_with_chunks(*, is_trial: bool = False) -> tuple[Course, Lesson]:
    suffix = uuid4().hex[:6]
    async with async_session_factory() as session:
        cat = Category(name=f"Cat Ex {suffix}", slug=f"cat-ex-{suffix}")
        session.add(cat)
        await session.commit()

        course = Course(
            title=f"Course Ex {suffix}",
            price=199000,
            status=CourseStatus.PUBLISHED,
            category_id=cat.id,
        )
        session.add(course)
        await session.commit()

        chapter = Chapter(course_id=course.id, title="Chương 1", order_index=0)
        session.add(chapter)
        await session.commit()

        lesson = Lesson(
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài giảng Indexed",
            order_index=0,
            duration_seconds=300.0,
            is_trial_allowed=is_trial,
        )
        session.add(lesson)
        await session.commit()

        video = Video(
            lesson_id=lesson.id,
            original_filename="lecture.mp4",
            file_size_bytes=1024000,
            mime_type="video/mp4",
            raw_storage_url=f"videos/{uuid4()}/raw/lecture.mp4",
            hls_master_url=f"https://cdn.example.com/hls/{uuid4()}/master.m3u8",
            duration_seconds=300.0,
            overall_status=VideoOverallStatus.COMPLETED,
        )
        session.add(video)
        await session.commit()

        transcript = Transcript(lesson_id=lesson.id, language="vi", version=1)
        session.add(transcript)
        await session.commit()

        c1 = LessonChunk(
            lesson_id=lesson.id,
            transcript_id=transcript.id,
            chunk_index=0,
            text="Phần đầu giới thiệu FastAPI và async event loop.",
            start_time=35.0,
            end_time=60.0,
            transcript_version=1,
            chunk_config_version="c1",
            is_active=True,
        )
        c2 = LessonChunk(
            lesson_id=lesson.id,
            transcript_id=transcript.id,
            chunk_index=1,
            text="Phần sau nói về PostgreSQL index sau mốc 120s.",
            start_time=150.0,
            end_time=190.0,
            transcript_version=1,
            chunk_config_version="c1",
            is_active=True,
        )
        session.add_all([c1, c2])
        await session.flush()

        session.add_all(
            [
                ChunkEmbedding(
                    chunk_id=c1.id,
                    embedding=_unit_vec(0),
                    embedding_model="gemini-embedding-2",
                    embedding_version="v1",
                    embedding_dim=1536,
                ),
                ChunkEmbedding(
                    chunk_id=c2.id,
                    embedding=_unit_vec(0),
                    embedding_model="gemini-embedding-2",
                    embedding_version="v1",
                    embedding_dim=1536,
                ),
            ]
        )
        await session.commit()
        return course, lesson


async def _enroll(user_id: UUID, course_id: UUID) -> None:
    async with async_session_factory() as session:
        session.add(Enrollment(user_id=user_id, course_id=course_id, source="free"))
        await session.commit()


async def _create_question(
    client: httpx.AsyncClient,
    token: str,
    payload: dict[str, object],
) -> dict[str, object]:
    resp = await client.post(
        "/api/admin/questions",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.anyio
async def test_in_video_quiz_theory_timestamp_and_student_flow() -> None:
    """Admin creates in_video_quiz (manual + semantic theory_timestamp); student takes & answers."""
    _admin, admin_token = await _create_user(UserRole.ADMIN)
    enrolled_student, enrolled_token = await _create_user(UserRole.STUDENT)
    _stranger, stranger_token = await _create_user(UserRole.STUDENT)
    course, lesson = await _setup_lesson_with_chunks(is_trial=False)
    await _enroll(enrolled_student.id, course.id)

    stub_embedder = _StubEmbeddingProvider(_unit_vec(0))
    app.dependency_overrides[get_embedding_provider] = lambda: stub_embedder

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            q_manual = await _create_question(
                client,
                admin_token,
                {
                    "type": "single_choice",
                    "content": "Mục tiêu chính của event loop trong FastAPI là gì?",
                    "options": [
                        {"key": "A", "content": "Xử lý bất đồng bộ nhiều I/O"},
                        {"key": "B", "content": "Tăng xung nhịp CPU"},
                    ],
                    "correct_answer": "A",
                    "explanation": "Event loop tối ưu hóa các tác vụ I/O-bound.",
                    "difficulty": "easy",
                    "lesson_id": str(lesson.id),
                    "theory_timestamp": 12.0,
                },
            )
            q_auto = await _create_question(
                client,
                admin_token,
                {
                    "type": "true_false",
                    "content": "FastAPI hỗ trợ xử lý bất đồng bộ với async/await?",
                    "options": [
                        {"key": "A", "content": "Đúng"},
                        {"key": "B", "content": "Sai"},
                    ],
                    "correct_answer": "TRUE",
                    "explanation": "FastAPI xây dựng trên Starlette ASGI nên hỗ trợ async.",
                    "difficulty": "easy",
                    "lesson_id": str(lesson.id),
                },
            )

            # Invalid in_video_quiz without trigger_timestamp -> 400
            bad_quiz = await client.post(
                "/api/admin/exams",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={
                    "title": "Quiz giữa video thiếu mốc",
                    "lesson_id": str(lesson.id),
                    "exam_type": "in_video_quiz",
                    "passing_score": 50,
                    "max_attempts": 0,
                    "question_ids": [q_manual["id"]],
                },
            )
            assert bad_quiz.status_code == 400

            # Valid in_video_quiz at trigger_timestamp = 120.0
            quiz_resp = await client.post(
                "/api/admin/exams",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={
                    "title": "Quiz kiểm tra nhanh phút thứ 2",
                    "lesson_id": str(lesson.id),
                    "exam_type": "in_video_quiz",
                    "trigger_timestamp": 120.0,
                    "time_limit": 0,
                    "passing_score": 50,
                    "max_attempts": 0,
                    "question_ids": [q_manual["id"], q_auto["id"]],
                },
            )
            assert quiz_resp.status_code == 201, quiz_resp.text
            quiz = quiz_resp.json()
            assert quiz["total_questions"] == 2
            assert quiz["questions"][0]["theory_timestamp"] == 12.0
            # c1 start_time=35.0 (< 120.0), pre-roll 2.5s => 32.5; c2 (150.0) excluded
            assert quiz["questions"][1]["theory_timestamp"] == 32.5
            # Only 1 embedding query called (manual question skipped search)
            assert stub_embedder.calls == 1

            # Unenrolled student gets 403 NOT_ENROLLED
            forbid = await client.get(
                f"/api/quizzes/{quiz['id']}",
                headers={"Authorization": f"Bearer {stranger_token}"},
            )
            assert forbid.status_code == 403
            assert forbid.json()["error"]["code"] == "NOT_ENROLLED"

            # Enrolled student fetches quiz: no answers/explanations leaked, no embedding calls
            get_quiz = await client.get(
                f"/api/quizzes/{quiz['id']}",
                headers={"Authorization": f"Bearer {enrolled_token}"},
            )
            assert get_quiz.status_code == 200
            q_body = get_quiz.json()
            assert q_body["total_questions"] == 2
            for item in q_body["questions"]:
                assert "correct_answer" not in item
                assert "explanation" not in item
                for opt in item["options"]:
                    assert set(opt.keys()) == {"key", "content"}
            assert stub_embedder.calls == 1

            # Student submits wrong answer first, then correct answer (upsert)
            wrong_ans = await client.post(
                "/api/quiz-responses",
                headers={"Authorization": f"Bearer {enrolled_token}"},
                json={
                    "quiz_id": quiz["id"],
                    "question_id": q_auto["id"],
                    "answer": "B",
                    "time_taken": 5,
                },
            )
            assert wrong_ans.status_code == 200
            assert wrong_ans.json() == {
                "correct": False,
                "correct_answer": "A",
                "explanation": "FastAPI xây dựng trên Starlette ASGI nên hỗ trợ async.",
                "theory_timestamp": 32.5,
            }

            right_ans = await client.post(
                "/api/quiz-responses",
                headers={"Authorization": f"Bearer {enrolled_token}"},
                json={
                    "quiz_id": quiz["id"],
                    "question_id": q_auto["id"],
                    "answer": "TRUE",
                    "time_taken": 3,
                },
            )
            assert right_ans.status_code == 200
            assert right_ans.json()["correct"] is True

            # Verify Lesson Player endpoint reflects quiz_markers.is_answered == True
            player_resp = await client.get(
                f"/api/lessons/{lesson.id}",
                headers={"Authorization": f"Bearer {enrolled_token}"},
            )
            assert player_resp.status_code == 200
            markers = player_resp.json()["quiz_markers"]
            assert len(markers) == 1
            assert markers[0]["quiz_id"] == quiz["id"]
            assert markers[0]["is_answered"] is True
    finally:
        app.dependency_overrides.pop(get_embedding_provider, None)


@pytest.mark.anyio
async def test_exercise_delivery_grading_attempts_and_error_cases() -> None:
    """Verify objective grading, multiple_choice exact match, incomplete answers, and max_attempts."""
    _admin, admin_token = await _create_user(UserRole.ADMIN)
    student, student_token = await _create_user(UserRole.STUDENT)
    course, lesson = await _setup_lesson_with_chunks(is_trial=False)
    await _enroll(student.id, course.id)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        q_sc = await _create_question(
            client,
            admin_token,
            {
                "type": "single_choice",
                "content": "Lệnh nào dùng để chạy migration lên phiên bản mới nhất?",
                "options": [
                    {"key": "A", "content": "alembic upgrade head"},
                    {"key": "B", "content": "alembic downgrade base"},
                ],
                "correct_answer": "A",
                "explanation": "upgrade head đưa DB tới revision mới nhất.",
                "difficulty": "easy",
                "lesson_id": str(lesson.id),
            },
        )
        q_mc = await _create_question(
            client,
            admin_token,
            {
                "type": "multiple_choice",
                "content": "Chọn các HTTP method an toàn (safe & idempotent) cho đọc dữ liệu?",
                "options": [
                    {"key": "A", "content": "GET"},
                    {"key": "B", "content": "POST"},
                    {"key": "C", "content": "HEAD"},
                    {"key": "D", "content": "DELETE"},
                ],
                "correct_answer": ["A", "C"],
                "explanation": "GET và HEAD không thay đổi trạng thái tài nguyên.",
                "difficulty": "medium",
                "lesson_id": str(lesson.id),
            },
        )

        # Create end_lesson_exam with max_attempts=2, time_limit=15 min, passing_score=70
        ex_resp = await client.post(
            "/api/admin/exams",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={
                "title": "Bài tập cuối bài FastAPI",
                "lesson_id": str(lesson.id),
                "exam_type": "end_lesson_exam",
                "time_limit": 15,
                "passing_score": 70,
                "max_attempts": 2,
                "question_ids": [q_sc["id"], q_mc["id"]],
            },
        )
        assert ex_resp.status_code == 201
        exercise_id = ex_resp.json()["id"]

        # Cannot create in_video_quiz with multiple_choice -> 400
        bad_ivq = await client.post(
            "/api/admin/exams",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={
                "title": "Quiz chứa multiple choice",
                "lesson_id": str(lesson.id),
                "exam_type": "in_video_quiz",
                "trigger_timestamp": 50.0,
                "passing_score": 50,
                "max_attempts": 0,
                "question_ids": [q_mc["id"]],
            },
        )
        assert bad_ivq.status_code == 400

        # GET /api/exercises/{id}: time_limit in seconds (900), attempts_used=0, no answers
        get_ex = await client.get(
            f"/api/exercises/{exercise_id}",
            headers={"Authorization": f"Bearer {student_token}"},
        )
        assert get_ex.status_code == 200
        ex_data = get_ex.json()
        assert ex_data["time_limit"] == 900
        assert ex_data["attempts_used"] == 0
        assert ex_data["total_questions"] == 2
        for q in ex_data["questions"]:
            assert "correct_answer" not in q
            assert "explanation" not in q

        # Incomplete answers -> 400 INCOMPLETE_ANSWERS
        incomplete = await client.post(
            f"/api/exercises/{exercise_id}/submit",
            headers={"Authorization": f"Bearer {student_token}"},
            json={"answers": [{"question_id": q_sc["id"], "answer": "A"}]},
        )
        assert incomplete.status_code == 400
        assert incomplete.json()["error"]["code"] == "INCOMPLETE_ANSWERS"

        # Attempt 1: 1 right, 1 partial multiple_choice (counts as wrong -> 50% < 70% => failed)
        sub1 = await client.post(
            f"/api/exercises/{exercise_id}/submit",
            headers={"Authorization": f"Bearer {student_token}"},
            json={
                "answers": [
                    {"question_id": q_sc["id"], "answer": "A"},
                    {"question_id": q_mc["id"], "answer": "A"},
                ],
                "time_spent": 45,
            },
        )
        assert sub1.status_code == 200
        b1 = sub1.json()
        assert b1["status"] == "graded"
        assert b1["score"] == 50.0
        assert b1["passed"] is False
        assert b1["attempts_remaining"] == 1
        assert len(b1["details"]) == 2
        assert b1["details"][0]["correct"] is True
        assert b1["details"][1]["correct"] is False
        assert b1["details"][1]["correct_answer"] == "A,C"

        # Attempt 2: both right -> 100% => passed, attempts_remaining=0
        sub2 = await client.post(
            f"/api/exercises/{exercise_id}/submit",
            headers={"Authorization": f"Bearer {student_token}"},
            json={
                "answers": [
                    {"question_id": q_sc["id"], "answer": "A"},
                    {"question_id": q_mc["id"], "answer": '["A","C"]'},
                ],
                "time_spent": 30,
            },
        )
        assert sub2.status_code == 200
        b2 = sub2.json()
        assert b2["status"] == "graded"
        assert b2["score"] == 100.0
        assert b2["passed"] is True
        assert b2["attempts_remaining"] == 0

        # Attempt 3: exceeds max_attempts -> 403 MAX_ATTEMPTS_REACHED
        sub3 = await client.post(
            f"/api/exercises/{exercise_id}/submit",
            headers={"Authorization": f"Bearer {student_token}"},
            json={
                "answers": [
                    {"question_id": q_sc["id"], "answer": "A"},
                    {"question_id": q_mc["id"], "answer": "A,C"},
                ],
            },
        )
        assert sub3.status_code == 403
        assert sub3.json()["error"]["code"] == "MAX_ATTEMPTS_REACHED"


@pytest.mark.anyio
async def test_exercise_with_essay_sets_pending_grading_and_persists_answers() -> None:
    """Exercise containing essay sets status=pending_grading, score=None, passed=None, details=None."""
    _admin, admin_token = await _create_user(UserRole.ADMIN)
    student, student_token = await _create_user(UserRole.STUDENT)
    course, lesson = await _setup_lesson_with_chunks(is_trial=False)
    await _enroll(student.id, course.id)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        q_tf = await _create_question(
            client,
            admin_token,
            {
                "type": "true_false",
                "content": "PostgreSQL hỗ trợ giao dịch ACID đầy đủ?",
                "options": [
                    {"key": "A", "content": "Đúng"},
                    {"key": "B", "content": "Sai"},
                ],
                "correct_answer": "A",
                "difficulty": "easy",
                "lesson_id": str(lesson.id),
            },
        )
        q_essay = await _create_question(
            client,
            admin_token,
            {
                "type": "essay",
                "content": "Trình bày cách hoạt động của B-Tree index trong PostgreSQL.",
                "difficulty": "hard",
                "lesson_id": str(lesson.id),
            },
        )

        ex_resp = await client.post(
            "/api/admin/exams",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={
                "title": "Bài tập hỗn hợp có tự luận",
                "lesson_id": str(lesson.id),
                "exam_type": "end_lesson_exam",
                "time_limit": 0,
                "passing_score": 50,
                "max_attempts": 0,
                "question_ids": [q_tf["id"], q_essay["id"]],
            },
        )
        assert ex_resp.status_code == 201
        exercise_id = ex_resp.json()["id"]

        # Essay too short (< 10 chars) -> 400 VALIDATION_ERROR
        short_essay = await client.post(
            f"/api/exercises/{exercise_id}/submit",
            headers={"Authorization": f"Bearer {student_token}"},
            json={
                "answers": [
                    {"question_id": q_tf["id"], "answer": "A"},
                    {"question_id": q_essay["id"], "answer": "Quá ngắn"},
                ]
            },
        )
        assert short_essay.status_code == 400
        assert short_essay.json()["error"]["code"] == "VALIDATION_ERROR"

        # Valid submission -> pending_grading
        sub = await client.post(
            f"/api/exercises/{exercise_id}/submit",
            headers={"Authorization": f"Bearer {student_token}"},
            json={
                "answers": [
                    {"question_id": q_tf["id"], "answer": "A"},
                    {
                        "question_id": q_essay["id"],
                        "answer": "B-Tree tổ chức khóa theo cấu trúc cây cân bằng để tìm kiếm log(N).",
                    },
                ]
            },
        )
        assert sub.status_code == 200
        body = sub.json()
        assert body["status"] == "pending_grading"
        assert body["score"] is None
        assert body["passed"] is None
        assert body["details"] is None

        # Verify persisted DB state
        async with async_session_factory() as session:
            attempt = (
                await session.execute(
                    select(ExerciseAttempt).where(ExerciseAttempt.id == UUID(body["submission_id"]))
                )
            ).scalar_one()
            assert attempt.status.value == "pending_grading"
            assert attempt.score is None
            ans_rows = (
                await session.execute(
                    select(AttemptAnswer).where(AttemptAnswer.attempt_id == attempt.id)
                )
            ).scalars().all()
            assert len(ans_rows) == 2
            essay_row = next(a for a in ans_rows if a.essay_answer is not None)
            assert essay_row.is_correct is None
            assert essay_row.points_awarded == 0
