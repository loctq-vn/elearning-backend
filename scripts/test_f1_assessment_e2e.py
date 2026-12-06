"""End-to-End Verification & Sample Data Handover Script for F1 Assessment (F1.01–F1.05).

Provides two modes:
  1. ``--seed-sample``: Idempotently creates a sample question bank (single_choice,
     multiple_choice, true_false, essay), an in-video quiz, and end-lesson exercises
     attached to a published lesson for FE integration handover.
  2. Default / ``--verify``: Runs an automated E2E verification across Admin & Student
     flows (6.1–6.6) against either local ASGI app or a remote staging ``--base-url``.

Usage:
  python scripts/test_f1_assessment_e2e.py --seed-sample
  python scripts/test_f1_assessment_e2e.py --verify
  python scripts/test_f1_assessment_e2e.py --seed-sample --verify
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from sqlalchemy import delete, select

from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import (
    Category,
    Chapter,
    Course,
    CourseStatus,
    Difficulty,
    Enrollment,
    Exam,
    ExamQuestion,
    ExamType,
    Lesson,
    Question,
    QuestionOption,
    QuestionType,
    User,
    UserRole,
)
from app.db.session import async_session_factory
from app.main import app

SAMPLE_QUIZ_TITLE = "[Mẫu F1] Quiz giữa video - FastAPI & Async"
SAMPLE_OBJECTIVE_EXAM_TITLE = "[Mẫu F1] Bài tập trắc nghiệm cuối bài"
SAMPLE_MIXED_EXAM_TITLE = "[Mẫu F1] Bài tập tổng hợp (có tự luận)"


async def _get_or_create_target_lesson() -> tuple[UUID, UUID, str]:
    """Find an existing published lesson or create a minimal published sample lesson."""
    async with async_session_factory() as session:
        stmt = (
            select(Lesson, Course)
            .join(Course, Course.id == Lesson.course_id)
            .where(Course.status == CourseStatus.PUBLISHED)
            .order_by(Course.created_at.asc(), Lesson.order_index.asc())
            .limit(1)
        )
        row = (await session.execute(stmt)).first()
        if row is not None:
            lesson, course = row
            return course.id, lesson.id, lesson.title

        cat = (await session.execute(select(Category).limit(1))).scalar_one_or_none()
        if cat is None:
            cat = Category(name="Lập trình mẫu", slug=f"lap-trinh-mau-{uuid4().hex[:6]}")
            session.add(cat)
            await session.flush()

        course = Course(
            title="Khóa học mẫu Assessment F1",
            category_id=cat.id,
            price=0,
            status=CourseStatus.PUBLISHED,
        )
        session.add(course)
        await session.flush()

        chapter = Chapter(course_id=course.id, title="Chương 1: Tổng quan", order_index=0)
        session.add(chapter)
        await session.flush()

        lesson = Lesson(
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài 1: Giới thiệu kiến trúc Backend",
            order_index=0,
            duration_seconds=300.0,
            is_trial_allowed=True,
        )
        session.add(lesson)
        await session.commit()
        return course.id, lesson.id, lesson.title


async def _upsert_sample_question(
    session,
    *,
    lesson_id: UUID,
    course_id: UUID,
    content: str,
    question_type: QuestionType,
    difficulty: Difficulty,
    explanation: str | None,
    theory_timestamp: float | None,
    options: list[tuple[str, str, bool]],
) -> Question:
    existing = (
        await session.execute(
            select(Question).where(Question.lesson_id == lesson_id, Question.content == content)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    q = Question(
        content=content,
        question_type=question_type,
        difficulty=difficulty,
        explanation=explanation,
        lesson_id=lesson_id,
        course_id=course_id,
        theory_timestamp=theory_timestamp,
    )
    session.add(q)
    await session.flush()

    for idx, (label, opt_content, is_correct) in enumerate(options):
        session.add(
            QuestionOption(
                question_id=q.id,
                label=label,
                content=opt_content,
                is_correct=is_correct,
                order_index=idx,
            )
        )
    return q


async def _upsert_sample_exam(
    session,
    *,
    title: str,
    lesson_id: UUID,
    course_id: UUID,
    exam_type: ExamType,
    trigger_timestamp: float | None,
    duration_minutes: int,
    passing_score: int,
    max_attempts: int,
    questions: list[Question],
) -> Exam:
    existing = (
        await session.execute(
            select(Exam).where(Exam.lesson_id == lesson_id, Exam.title == title)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    exam = Exam(
        title=title,
        lesson_id=lesson_id,
        course_id=course_id,
        exam_type=exam_type,
        trigger_timestamp=trigger_timestamp,
        duration_minutes=duration_minutes,
        passing_score=passing_score,
        max_attempts=max_attempts,
    )
    session.add(exam)
    await session.flush()

    for idx, q in enumerate(questions, start=1):
        session.add(
            ExamQuestion(
                exam_id=exam.id,
                question_id=q.id,
                order_index=idx,
                points=1,
                trigger_timestamp=trigger_timestamp,
                theory_timestamp=q.theory_timestamp if exam_type == ExamType.IN_VIDEO_QUIZ else None,
            )
        )
    return exam


async def seed_sample_assessment() -> dict[str, str]:
    """Idempotently seed sample question bank + quiz + exercises for FE handover."""
    course_id, lesson_id, lesson_title = await _get_or_create_target_lesson()

    async with async_session_factory() as session:
        q1 = await _upsert_sample_question(
            session,
            lesson_id=lesson_id,
            course_id=course_id,
            content="FastAPI sử dụng thư viện nào để kiểm tra dữ liệu đầu vào và sinh OpenAPI?",
            question_type=QuestionType.SINGLE_CHOICE,
            difficulty=Difficulty.EASY,
            explanation="FastAPI tích hợp chặt chẽ với Pydantic v2 để validate schema.",
            theory_timestamp=18.0,
            options=[
                ("A", "Pydantic", True),
                ("B", "Marshmallow", False),
                ("C", "Cerberus", False),
                ("D", "WTForms", False),
            ],
        )
        q2 = await _upsert_sample_question(
            session,
            lesson_id=lesson_id,
            course_id=course_id,
            content="Trong Python bất đồng bộ, từ khóa await chỉ dùng được bên trong hàm async def?",
            question_type=QuestionType.TRUE_FALSE,
            difficulty=Difficulty.EASY,
            explanation="await chỉ hợp lệ bên trong coroutine function (async def).",
            theory_timestamp=45.0,
            options=[
                ("A", "Đúng", True),
                ("B", "Sai", False),
            ],
        )
        q3 = await _upsert_sample_question(
            session,
            lesson_id=lesson_id,
            course_id=course_id,
            content="Những thành phần nào nằm trong kiến trúc 4 lớp chuẩn của dự án Backend?",
            question_type=QuestionType.MULTIPLE_CHOICE,
            difficulty=Difficulty.MEDIUM,
            explanation="Mỗi module nghiệp vụ gồm router, schemas, service và repository.",
            theory_timestamp=None,
            options=[
                ("A", "router.py", True),
                ("B", "service.py", True),
                ("C", "repository.py", True),
                ("D", "webpack.config.js", False),
            ],
        )
        q4 = await _upsert_sample_question(
            session,
            lesson_id=lesson_id,
            course_id=course_id,
            content="Vì sao không được giữ transaction cơ sở dữ liệu mở khi gọi API AI bên ngoài?",
            question_type=QuestionType.ESSAY,
            difficulty=Difficulty.HARD,
            explanation="Giữ transaction mở lâu gây chiếm connection pool và deadlock.",
            theory_timestamp=None,
            options=[],
        )

        in_video_quiz = await _upsert_sample_exam(
            session,
            title=SAMPLE_QUIZ_TITLE,
            lesson_id=lesson_id,
            course_id=course_id,
            exam_type=ExamType.IN_VIDEO_QUIZ,
            trigger_timestamp=90.0,
            duration_minutes=0,
            passing_score=50,
            max_attempts=0,
            questions=[q1, q2],
        )
        obj_exercise = await _upsert_sample_exam(
            session,
            title=SAMPLE_OBJECTIVE_EXAM_TITLE,
            lesson_id=lesson_id,
            course_id=course_id,
            exam_type=ExamType.END_LESSON_EXAM,
            trigger_timestamp=None,
            duration_minutes=15,
            passing_score=70,
            max_attempts=3,
            questions=[q1, q2, q3],
        )
        mixed_exercise = await _upsert_sample_exam(
            session,
            title=SAMPLE_MIXED_EXAM_TITLE,
            lesson_id=lesson_id,
            course_id=course_id,
            exam_type=ExamType.END_LESSON_EXAM,
            trigger_timestamp=None,
            duration_minutes=20,
            passing_score=60,
            max_attempts=2,
            questions=[q1, q4],
        )
        await session.commit()

        return {
            "course_id": str(course_id),
            "lesson_id": str(lesson_id),
            "lesson_title": lesson_title,
            "in_video_quiz_id": str(in_video_quiz.id),
            "objective_exercise_id": str(obj_exercise.id),
            "mixed_exercise_id": str(mixed_exercise.id),
        }


async def run_e2e_verification(base_url: str | None) -> None:
    """Execute full F1.01–F1.04 verification flow and clean up temporary test records."""
    suffix = uuid4().hex[:8]
    created_ids: dict[str, UUID | None] = {
        "admin": None,
        "student": None,
        "category": None,
    }

    async with async_session_factory() as session:
        admin = User(
            id=uuid4(),
            full_name=f"F1 E2E Admin {suffix}",
            email=f"f1_e2e_admin_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=UserRole.ADMIN,
            is_verified=True,
            is_locked=False,
        )
        student = User(
            id=uuid4(),
            full_name=f"F1 E2E Student {suffix}",
            email=f"f1_e2e_student_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=UserRole.STUDENT,
            is_verified=True,
            is_locked=False,
        )
        cat = Category(name=f"F1 E2E Cat {suffix}", slug=f"f1-e2e-{suffix}")
        session.add_all([admin, student, cat])
        await session.flush()

        course = Course(
            title=f"F1 E2E Course {suffix}",
            category_id=cat.id,
            price=0,
            status=CourseStatus.PUBLISHED,
        )
        session.add(course)
        await session.flush()

        chapter = Chapter(course_id=course.id, title="Chương 1", order_index=0)
        session.add(chapter)
        await session.flush()

        lesson = Lesson(
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài E2E Assessment",
            order_index=0,
            duration_seconds=240.0,
        )
        session.add(lesson)
        await session.flush()

        session.add(Enrollment(user_id=student.id, course_id=course.id, source="free"))
        await session.commit()

        created_ids["admin"] = admin.id
        created_ids["student"] = student.id
        created_ids["category"] = cat.id

    admin_token = create_access_token(created_ids["admin"])  # type: ignore[arg-type]
    student_token = create_access_token(created_ids["student"])  # type: ignore[arg-type]

    transport = None if base_url else httpx.ASGITransport(app=app)
    client_kwargs = {"base_url": base_url} if base_url else {"transport": transport, "base_url": "http://test"}

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            # 1. Create question
            q_resp = await client.post(
                "/api/admin/questions",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={
                    "type": "single_choice",
                    "content": "Câu hỏi kiểm thử E2E F1: FastAPI chạy trên chuẩn ASGI nào?",
                    "options": [
                        {"key": "A", "content": "Starlette"},
                        {"key": "B", "content": "Flask"},
                    ],
                    "correct_answer": "A",
                    "explanation": "FastAPI kế thừa trực tiếp từ Starlette.",
                    "difficulty": "easy",
                    "lesson_id": str(lesson.id),
                    "theory_timestamp": 15.0,
                },
            )
            assert q_resp.status_code == 201, q_resp.text
            q_id = q_resp.json()["id"]

            # 2. Create in_video_quiz & end_lesson_exam
            quiz_resp = await client.post(
                "/api/admin/exams",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={
                    "title": "Quiz E2E F1",
                    "lesson_id": str(lesson.id),
                    "exam_type": "in_video_quiz",
                    "trigger_timestamp": 60.0,
                    "time_limit": 0,
                    "passing_score": 50,
                    "max_attempts": 0,
                    "question_ids": [q_id],
                },
            )
            assert quiz_resp.status_code == 201, quiz_resp.text
            quiz_id = quiz_resp.json()["id"]

            ex_resp = await client.post(
                "/api/admin/exams",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={
                    "title": "Exercise E2E F1",
                    "lesson_id": str(lesson.id),
                    "exam_type": "end_lesson_exam",
                    "time_limit": 10,
                    "passing_score": 80,
                    "max_attempts": 1,
                    "question_ids": [q_id],
                },
            )
            assert ex_resp.status_code == 201, ex_resp.text
            ex_id = ex_resp.json()["id"]

            # 3. Student quiz flow
            get_quiz = await client.get(
                f"/api/quizzes/{quiz_id}",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert get_quiz.status_code == 200, get_quiz.text
            assert get_quiz.json()["total_questions"] == 1

            quiz_ans = await client.post(
                "/api/quiz-responses",
                headers={"Authorization": f"Bearer {student_token}"},
                json={"quiz_id": quiz_id, "question_id": q_id, "answer": "A", "time_taken": 4},
            )
            assert quiz_ans.status_code == 200, quiz_ans.text
            assert quiz_ans.json()["correct"] is True

            # 4. Student exercise flow
            get_ex = await client.get(
                f"/api/exercises/{ex_id}",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert get_ex.status_code == 200, get_ex.text
            assert get_ex.json()["time_limit"] == 600

            sub_ex = await client.post(
                f"/api/exercises/{ex_id}/submit",
                headers={"Authorization": f"Bearer {student_token}"},
                json={"answers": [{"question_id": q_id, "answer": "A"}], "time_spent": 12},
            )
            assert sub_ex.status_code == 200, sub_ex.text
            assert sub_ex.json()["status"] == "graded"
            assert sub_ex.json()["score"] == 100.0
            assert sub_ex.json()["passed"] is True

        print("E2E_VERIFY_OK: All F1.01-F1.04 assertions passed.")
    finally:
        async with async_session_factory() as session:
            if created_ids["category"] is not None:
                await session.execute(delete(Course).where(Course.category_id == created_ids["category"]))
                await session.execute(delete(Category).where(Category.id == created_ids["category"]))
            for uid_key in ("admin", "student"):
                uid = created_ids[uid_key]
                if uid is not None:
                    await session.execute(delete(User).where(User.id == uid))
            await session.commit()


async def main() -> None:
    parser = argparse.ArgumentParser(description="F1 Assessment sample seed and E2E verification.")
    parser.add_argument("--seed-sample", action="store_true", help="Seed sample question bank & exams")
    parser.add_argument("--verify", action="store_true", help="Run E2E verification flow")
    parser.add_argument("--base-url", default=None, help="Optional remote staging URL")
    args = parser.parse_args()

    if not args.seed_sample and not args.verify:
        args.verify = True

    if args.seed_sample:
        seeded = await seed_sample_assessment()
        print("SEEDED_SAMPLE_ASSESSMENT:")
        print(json.dumps(seeded, indent=2, ensure_ascii=False))

    if args.verify:
        await run_e2e_verification(args.base_url)


if __name__ == "__main__":
    asyncio.run(main())
