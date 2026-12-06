"""Integration tests for Admin Question Bank API (F1.01 — Contract 08 §6.5)."""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import (
    Category,
    Chapter,
    Course,
    CourseStatus,
    Exam,
    ExamQuestion,
    ExamType,
    Lesson,
    QuestionOption,
    User,
    UserRole,
)
from app.db.session import async_session_factory
from app.main import app


async def _create_user(role: UserRole) -> tuple[User, str]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        user = User(
            id=uuid4(),
            full_name=f"User Q {suffix}",
            email=f"user_q_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=role,
            is_verified=True,
            is_locked=False,
        )
        session.add(user)
        await session.commit()
        return user, create_access_token(user.id)


async def _setup_lesson() -> tuple[Course, Lesson]:
    suffix = uuid4().hex[:6]
    async with async_session_factory() as session:
        cat = Category(name=f"Cat Q {suffix}", slug=f"cat-q-{suffix}")
        session.add(cat)
        await session.commit()

        course = Course(
            title=f"Course Q {suffix}",
            price=0,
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
            title="Bài học mẫu",
            order_index=0,
            duration_seconds=300.0,
        )
        session.add(lesson)
        await session.commit()
        return course, lesson


@pytest.mark.anyio
async def test_question_bank_crud_filters_and_permissions() -> None:
    """Admin can create, list/filter, update, and delete all question types; students get 403."""
    _admin, admin_token = await _create_user(UserRole.ADMIN)
    _student, student_token = await _create_user(UserRole.STUDENT)
    course, lesson = await _setup_lesson()
    headers = {"Authorization": f"Bearer {admin_token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Student cannot access admin questions
        forbid_resp = await client.get(
            "/api/admin/questions",
            headers={"Authorization": f"Bearer {student_token}"},
        )
        assert forbid_resp.status_code == 403
        assert forbid_resp.json()["error"]["code"] == "FORBIDDEN"

        # 1. Single choice
        r1 = await client.post(
            "/api/admin/questions",
            headers=headers,
            json={
                "type": "single_choice",
                "content": "Độ phức tạp trung bình của QuickSort là bao nhiêu?",
                "options": [
                    {"key": "A", "content": "O(n log n)"},
                    {"key": "B", "content": "O(n^2)"},
                    {"key": "C", "content": "O(n)"},
                    {"key": "D", "content": "O(1)"},
                ],
                "correct_answer": "A",
                "explanation": "QuickSort chia đôi mảng trung bình log n tầng.",
                "difficulty": "medium",
                "lesson_id": str(lesson.id),
                "theory_timestamp": 42.5,
            },
        )
        assert r1.status_code == 201
        q1 = r1.json()
        assert q1["type"] == "single_choice"
        assert q1["correct_answer"] == "A"
        assert q1["course_id"] == str(course.id)
        assert q1["theory_timestamp"] == 42.5
        assert len(q1["options"]) == 4

        # 2. Multiple choice with JSON string correct_answer
        r2 = await client.post(
            "/api/admin/questions",
            headers=headers,
            json={
                "type": "multiple_choice",
                "content": "Những cấu trúc dữ liệu nào sau đây là tuyến tính?",
                "options": [
                    {"key": "A", "content": "Mảng (Array)"},
                    {"key": "B", "content": "Cây nhị phân"},
                    {"key": "C", "content": "Ngăn xếp (Stack)"},
                    {"key": "D", "content": "Đồ thị"},
                ],
                "correct_answer": '["A", "C"]',
                "difficulty": "easy",
                "lesson_id": str(lesson.id),
            },
        )
        assert r2.status_code == 201
        q2 = r2.json()
        assert q2["correct_answer"] == ["A", "C"]

        # 3. True/False with TRUE/FALSE normalization
        r3 = await client.post(
            "/api/admin/questions",
            headers=headers,
            json={
                "type": "true_false",
                "content": "Python sử dụng Garbage Collection để giải phóng bộ nhớ?",
                "options": [
                    {"key": "A", "content": "Đúng"},
                    {"key": "B", "content": "Sai"},
                ],
                "correct_answer": "TRUE",
                "difficulty": "easy",
                "lesson_id": str(lesson.id),
            },
        )
        assert r3.status_code == 201
        assert r3.json()["correct_answer"] == "A"

        # 4. Essay
        r4 = await client.post(
            "/api/admin/questions",
            headers=headers,
            json={
                "type": "essay",
                "content": "Hãy trình bày sự khác biệt giữa Process và Thread.",
                "difficulty": "hard",
                "lesson_id": str(lesson.id),
            },
        )
        assert r4.status_code == 201
        q4 = r4.json()
        assert q4["options"] == []
        assert q4["correct_answer"] is None

        # List with filters
        list_resp = await client.get(
            "/api/admin/questions",
            headers=headers,
            params={
                "lesson_id": str(lesson.id),
                "type": "single_choice",
                "difficulty": "medium",
                "search": "QuickSort",
            },
        )
        assert list_resp.status_code == 200
        body = list_resp.json()
        assert body["total"] == 1
        assert body["data"][0]["id"] == q1["id"]

        # Update question
        upd_resp = await client.put(
            f"/api/admin/questions/{q1['id']}",
            headers=headers,
            json={
                "content": "Độ phức tạp tốt nhất của QuickSort là bao nhiêu?",
                "correct_answer": "B",
                "difficulty": "hard",
            },
        )
        assert upd_resp.status_code == 200
        assert upd_resp.json()["correct_answer"] == "B"
        assert upd_resp.json()["difficulty"] == "hard"

        # Delete unlinked question succeeds and removes options
        del_resp = await client.delete(f"/api/admin/questions/{q2['id']}", headers=headers)
        assert del_resp.status_code == 200
        async with async_session_factory() as session:
            opts = (
                await session.execute(
                    select(QuestionOption).where(QuestionOption.question_id == q2["id"])
                )
            ).scalars().all()
            assert opts == []


@pytest.mark.anyio
async def test_question_validation_errors_and_delete_in_use_conflict() -> None:
    """Invalid payloads return 400 VALIDATION_ERROR; deleting a linked question returns 409."""
    admin, admin_token = await _create_user(UserRole.ADMIN)
    course, lesson = await _setup_lesson()
    headers = {"Authorization": f"Bearer {admin_token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Essay with options -> 400
        bad1 = await client.post(
            "/api/admin/questions",
            headers=headers,
            json={
                "type": "essay",
                "content": "Giải thích kiến trúc RESTful API chuẩn mực.",
                "options": [{"key": "A", "content": "Không hợp lệ"}],
                "difficulty": "easy",
            },
        )
        assert bad1.status_code == 400
        assert bad1.json()["error"]["code"] == "VALIDATION_ERROR"

        # Single choice with unknown correct_answer -> 400
        bad2 = await client.post(
            "/api/admin/questions",
            headers=headers,
            json={
                "type": "single_choice",
                "content": "Câu hỏi trắc nghiệm chọn một đáp án sai key.",
                "options": [
                    {"key": "A", "content": "Phương án A"},
                    {"key": "B", "content": "Phương án B"},
                ],
                "correct_answer": "D",
                "difficulty": "easy",
            },
        )
        assert bad2.status_code == 400
        assert bad2.json()["error"]["code"] == "VALIDATION_ERROR"

        # Create valid question and link to an exam directly
        ok_resp = await client.post(
            "/api/admin/questions",
            headers=headers,
            json={
                "type": "single_choice",
                "content": "HTTP status code nào biểu thị tạo tài nguyên thành công?",
                "options": [
                    {"key": "A", "content": "200 OK"},
                    {"key": "B", "content": "201 Created"},
                ],
                "correct_answer": "B",
                "difficulty": "easy",
                "lesson_id": str(lesson.id),
            },
        )
        assert ok_resp.status_code == 201
        q_id = ok_resp.json()["id"]

        async with async_session_factory() as session:
            exam = Exam(
                title="Đề kiểm tra HTTP",
                lesson_id=lesson.id,
                course_id=course.id,
                exam_type=ExamType.END_LESSON_EXAM,
                passing_score=50,
                max_attempts=1,
                created_by=admin.id,
            )
            session.add(exam)
            await session.flush()
            session.add(ExamQuestion(exam_id=exam.id, question_id=q_id, order_index=1, points=1))
            await session.commit()

        conflict_resp = await client.delete(f"/api/admin/questions/{q_id}", headers=headers)
        assert conflict_resp.status_code == 409
        assert conflict_resp.json()["error"]["code"] == "QUESTION_IN_USE"
