"""Exams, exam questions, and student attempts data access layer (Doc 09 §5.5)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.schema import (
    AttemptAnswer,
    AttemptStatus,
    ChunkEmbedding,
    Course,
    Enrollment,
    Exam,
    ExamQuestion,
    ExamType,
    ExerciseAttempt,
    Lesson,
    LessonChunk,
    Question,
    QuestionOption,
)


class ExamRepository:
    """Repository handling DB queries and writes for exams and attempts."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_lesson(self, lesson_id: UUID) -> Lesson | None:
        """Fetch lesson by ID."""
        return (await self.db.execute(select(Lesson).where(Lesson.id == lesson_id))).scalar_one_or_none()

    async def get_course(self, course_id: UUID) -> Course | None:
        """Fetch course by ID."""
        return (await self.db.execute(select(Course).where(Course.id == course_id))).scalar_one_or_none()

    async def is_user_enrolled(self, course_id: UUID, user_id: UUID) -> bool:
        """Check if user is enrolled in the given course."""
        stmt = select(Enrollment.id).where(
            Enrollment.course_id == course_id,
            Enrollment.user_id == user_id,
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def get_exam_by_id(self, exam_id: UUID) -> Exam | None:
        """Fetch exam by ID."""
        return (await self.db.execute(select(Exam).where(Exam.id == exam_id))).scalar_one_or_none()

    async def get_questions_by_ids(self, question_ids: Sequence[UUID]) -> dict[UUID, Question]:
        """Fetch questions keyed by ID."""
        if not question_ids:
            return {}
        stmt = select(Question).where(Question.id.in_(list(question_ids)))
        rows = (await self.db.execute(stmt)).scalars().all()
        return {q.id: q for q in rows}

    async def get_exam_questions_with_details(
        self, exam_id: UUID
    ) -> list[tuple[ExamQuestion, Question, list[QuestionOption]]]:
        """Fetch ordered exam_questions with their Question and ordered QuestionOptions."""
        stmt = (
            select(ExamQuestion, Question)
            .join(Question, Question.id == ExamQuestion.question_id)
            .where(ExamQuestion.exam_id == exam_id)
            .order_by(ExamQuestion.order_index.asc())
        )
        rows = (await self.db.execute(stmt)).all()
        if not rows:
            return []

        question_ids = [q.id for _, q in rows]
        opt_stmt = (
            select(QuestionOption)
            .where(QuestionOption.question_id.in_(question_ids))
            .order_by(QuestionOption.question_id.asc(), QuestionOption.order_index.asc())
        )
        options = (await self.db.execute(opt_stmt)).scalars().all()
        options_map: dict[UUID, list[QuestionOption]] = {qid: [] for qid in question_ids}
        for opt in options:
            options_map.setdefault(opt.question_id, []).append(opt)

        return [(eq, q, options_map.get(q.id, [])) for eq, q in rows]

    async def has_indexed_chunks_before(
        self,
        *,
        lesson_id: UUID,
        trigger_timestamp: float,
        embedding_version: str,
    ) -> bool:
        """Check whether active indexed chunks exist before ``trigger_timestamp``."""
        stmt = (
            select(LessonChunk.id)
            .join(ChunkEmbedding, ChunkEmbedding.chunk_id == LessonChunk.id)
            .where(
                LessonChunk.lesson_id == lesson_id,
                LessonChunk.is_active.is_(True),
                ChunkEmbedding.embedding_version == embedding_version,
                LessonChunk.start_time.is_not(None),
                LessonChunk.start_time < trigger_timestamp,
            )
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def find_best_theory_start_time(
        self,
        *,
        lesson_id: UUID,
        query_embedding: Sequence[float],
        trigger_timestamp: float,
        embedding_version: str,
    ) -> float | None:
        """Query pgvector for the most relevant active chunk in ``[0, trigger_timestamp)``."""
        distance_expr = ChunkEmbedding.embedding.cosine_distance(list(query_embedding))
        stmt = (
            select(LessonChunk.start_time)
            .join(ChunkEmbedding, ChunkEmbedding.chunk_id == LessonChunk.id)
            .where(
                LessonChunk.lesson_id == lesson_id,
                LessonChunk.is_active.is_(True),
                ChunkEmbedding.embedding_version == embedding_version,
                LessonChunk.start_time.is_not(None),
                LessonChunk.start_time >= 0.0,
                LessonChunk.start_time < trigger_timestamp,
            )
            .order_by(distance_expr.asc())
            .limit(1)
        )
        start_time = (await self.db.execute(stmt)).scalar_one_or_none()
        return float(start_time) if start_time is not None else None

    async def create_exam(
        self,
        *,
        title: str,
        lesson_id: UUID | None,
        course_id: UUID | None,
        exam_type: ExamType,
        trigger_timestamp: float | None,
        duration_minutes: int,
        passing_score: int,
        max_attempts: int,
        created_by: UUID | None,
        exam_questions: Sequence[tuple[UUID, int, int, float | None, float | None]],
    ) -> Exam:
        """Create an exam and its ordered exam_questions atomically."""
        exam = Exam(
            title=title,
            lesson_id=lesson_id,
            course_id=course_id,
            exam_type=exam_type,
            trigger_timestamp=trigger_timestamp,
            duration_minutes=duration_minutes,
            passing_score=passing_score,
            max_attempts=max_attempts,
            created_by=created_by,
        )
        self.db.add(exam)
        await self.db.flush()

        for q_id, order_index, points, q_trigger_ts, q_theory_ts in exam_questions:
            self.db.add(
                ExamQuestion(
                    exam_id=exam.id,
                    question_id=q_id,
                    order_index=order_index,
                    points=points,
                    trigger_timestamp=q_trigger_ts,
                    theory_timestamp=q_theory_ts,
                )
            )

        await self.db.commit()
        await self.db.refresh(exam)
        return exam

    async def update_exam(
        self,
        exam: Exam,
        *,
        title: str,
        lesson_id: UUID | None,
        course_id: UUID | None,
        exam_type: ExamType,
        trigger_timestamp: float | None,
        duration_minutes: int,
        passing_score: int,
        max_attempts: int,
        exam_questions: Sequence[tuple[UUID, int, int, float | None, float | None]] | None,
    ) -> Exam:
        """Update an exam and optionally replace its linked exam_questions atomically."""
        exam.title = title
        exam.lesson_id = lesson_id
        exam.course_id = course_id
        exam.exam_type = exam_type
        exam.trigger_timestamp = trigger_timestamp
        exam.duration_minutes = duration_minutes
        exam.passing_score = passing_score
        exam.max_attempts = max_attempts
        exam.updated_at = datetime.now(timezone.utc)

        if exam_questions is not None:
            await self.db.execute(delete(ExamQuestion).where(ExamQuestion.exam_id == exam.id))
            await self.db.flush()
            for q_id, order_index, points, q_trigger_ts, q_theory_ts in exam_questions:
                self.db.add(
                    ExamQuestion(
                        exam_id=exam.id,
                        question_id=q_id,
                        order_index=order_index,
                        points=points,
                        trigger_timestamp=q_trigger_ts,
                        theory_timestamp=q_theory_ts,
                    )
                )

        await self.db.commit()
        await self.db.refresh(exam)
        return exam

    async def count_submitted_attempts(self, exam_id: UUID, student_id: UUID) -> int:
        """Count completed/submitted attempts for one student on one exam."""
        stmt = select(func.count(ExerciseAttempt.id)).where(
            ExerciseAttempt.exam_id == exam_id,
            ExerciseAttempt.student_id == student_id,
            ExerciseAttempt.status != AttemptStatus.IN_PROGRESS,
        )
        return int((await self.db.execute(stmt)).scalar() or 0)

    async def get_attempt_numbers_for_update(
        self, exam_id: UUID, student_id: UUID
    ) -> list[int]:
        """Lock existing attempt rows for the student/exam to compute next attempt safely."""
        stmt = (
            select(ExerciseAttempt.attempt_number)
            .where(
                ExerciseAttempt.exam_id == exam_id,
                ExerciseAttempt.student_id == student_id,
            )
            .with_for_update()
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def record_quiz_response(
        self,
        *,
        quiz_id: UUID,
        student_id: UUID,
        question_id: UUID,
        selected_option_ids: list[str],
        is_correct: bool,
        points_awarded: int,
    ) -> None:
        """Upsert an in-video quiz attempt and answer so quiz_markers reflect answered state."""
        stmt = (
            select(ExerciseAttempt)
            .where(
                ExerciseAttempt.exam_id == quiz_id,
                ExerciseAttempt.student_id == student_id,
                ExerciseAttempt.attempt_number == 1,
            )
            .with_for_update()
        )
        attempt = (await self.db.execute(stmt)).scalar_one_or_none()
        now = datetime.now(timezone.utc)
        if attempt is None:
            attempt = ExerciseAttempt(
                exam_id=quiz_id,
                student_id=student_id,
                attempt_number=1,
                status=AttemptStatus.GRADED,
                submitted_at=now,
            )
            self.db.add(attempt)
            await self.db.flush()
        else:
            attempt.status = AttemptStatus.GRADED
            attempt.submitted_at = now

        upsert_stmt = (
            pg_insert(AttemptAnswer)
            .values(
                attempt_id=attempt.id,
                question_id=question_id,
                selected_option_ids=selected_option_ids,
                essay_answer=None,
                is_correct=is_correct,
                points_awarded=points_awarded,
            )
            .on_conflict_do_update(
                constraint="uq_attempt_answers_attempt_question",
                set_={
                    "selected_option_ids": selected_option_ids,
                    "is_correct": is_correct,
                    "points_awarded": points_awarded,
                },
            )
        )
        await self.db.execute(upsert_stmt)
        await self.db.commit()

    async def create_submitted_attempt(
        self,
        *,
        exam_id: UUID,
        student_id: UUID,
        attempt_number: int,
        score: int | None,
        max_score: int,
        is_passed: bool | None,
        status: AttemptStatus,
        started_at: datetime,
        submitted_at: datetime,
        answers: Sequence[tuple[UUID, list[str] | None, str | None, bool | None, int]],
    ) -> ExerciseAttempt:
        """Persist an exercise attempt and all its graded/pending answers atomically."""
        attempt = ExerciseAttempt(
            exam_id=exam_id,
            student_id=student_id,
            attempt_number=attempt_number,
            score=score,
            max_score=max_score,
            is_passed=is_passed,
            status=status,
            started_at=started_at,
            submitted_at=submitted_at,
        )
        self.db.add(attempt)
        await self.db.flush()

        for question_id, selected_option_ids, essay_answer, is_correct, points_awarded in answers:
            self.db.add(
                AttemptAnswer(
                    attempt_id=attempt.id,
                    question_id=question_id,
                    selected_option_ids=selected_option_ids,
                    essay_answer=essay_answer,
                    is_correct=is_correct,
                    points_awarded=points_awarded,
                )
            )

        await self.db.commit()
        await self.db.refresh(attempt)
        return attempt
