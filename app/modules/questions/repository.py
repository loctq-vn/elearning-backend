"""Questions data access layer (Doc 09 questions & question_options)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.schema import (
    Difficulty,
    ExamQuestion,
    Lesson,
    Question,
    QuestionOption,
    QuestionType,
)


class QuestionRepository:
    """Repository handling database operations for the question bank."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_lesson(self, lesson_id: UUID) -> Lesson | None:
        """Fetch a lesson by ID."""
        stmt = select(Lesson).where(Lesson.id == lesson_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_question_by_id(self, question_id: UUID) -> Question | None:
        """Fetch a question by ID."""
        stmt = select(Question).where(Question.id == question_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_options_for_questions(
        self, question_ids: Sequence[UUID]
    ) -> dict[UUID, list[QuestionOption]]:
        """Batch-fetch ordered options for a list of question IDs."""
        if not question_ids:
            return {}
        stmt = (
            select(QuestionOption)
            .where(QuestionOption.question_id.in_(list(question_ids)))
            .order_by(QuestionOption.question_id.asc(), QuestionOption.order_index.asc())
        )
        rows = (await self.db.execute(stmt)).scalars().all()
        grouped: dict[UUID, list[QuestionOption]] = {qid: [] for qid in question_ids}
        for option in rows:
            grouped.setdefault(option.question_id, []).append(option)
        return grouped

    async def list_questions(
        self,
        *,
        page: int,
        page_size: int,
        question_type: QuestionType | None = None,
        difficulty: Difficulty | None = None,
        lesson_id: UUID | None = None,
        search: str | None = None,
    ) -> tuple[list[Question], int]:
        """List questions with optional filters and pagination."""
        filters = []
        if question_type is not None:
            filters.append(Question.question_type == question_type)
        if difficulty is not None:
            filters.append(Question.difficulty == difficulty)
        if lesson_id is not None:
            filters.append(Question.lesson_id == lesson_id)
        if search:
            cleaned = search.strip()
            if cleaned:
                filters.append(Question.content.ilike(f"%{cleaned}%"))

        count_stmt = select(func.count(Question.id))
        if filters:
            count_stmt = count_stmt.where(*filters)
        total = int((await self.db.execute(count_stmt)).scalar() or 0)

        items_stmt = select(Question)
        if filters:
            items_stmt = items_stmt.where(*filters)
        items_stmt = (
            items_stmt.order_by(Question.created_at.desc(), Question.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        items = list((await self.db.execute(items_stmt)).scalars().all())
        return items, total

    async def create_question(
        self,
        *,
        content: str,
        question_type: QuestionType,
        explanation: str | None,
        difficulty: Difficulty,
        lesson_id: UUID | None,
        course_id: UUID | None,
        theory_timestamp: float | None,
        created_by: UUID | None,
        options: Sequence[tuple[str, str, bool, int]],
    ) -> tuple[Question, list[QuestionOption]]:
        """Persist a new question and its options inside the current session."""
        question = Question(
            content=content,
            question_type=question_type,
            explanation=explanation,
            difficulty=difficulty,
            lesson_id=lesson_id,
            course_id=course_id,
            theory_timestamp=theory_timestamp,
            created_by=created_by,
        )
        self.db.add(question)
        await self.db.flush()

        option_models: list[QuestionOption] = []
        for label, opt_content, is_correct, order_index in options:
            opt = QuestionOption(
                question_id=question.id,
                label=label,
                content=opt_content,
                is_correct=is_correct,
                order_index=order_index,
            )
            self.db.add(opt)
            option_models.append(opt)

        await self.db.commit()
        await self.db.refresh(question)
        for opt in option_models:
            await self.db.refresh(opt)
        return question, option_models

    async def update_question(
        self,
        question: Question,
        *,
        content: str,
        question_type: QuestionType,
        explanation: str | None,
        difficulty: Difficulty,
        lesson_id: UUID | None,
        course_id: UUID | None,
        theory_timestamp: float | None,
        options: Sequence[tuple[str, str, bool, int]] | None,
    ) -> tuple[Question, list[QuestionOption]]:
        """Update a question and optionally replace its options atomically."""
        question.content = content
        question.question_type = question_type
        question.explanation = explanation
        question.difficulty = difficulty
        question.lesson_id = lesson_id
        question.course_id = course_id
        question.theory_timestamp = theory_timestamp
        question.updated_at = datetime.now(timezone.utc)

        if options is not None:
            await self.db.execute(
                delete(QuestionOption).where(QuestionOption.question_id == question.id)
            )
            await self.db.flush()
            option_models: list[QuestionOption] = []
            for label, opt_content, is_correct, order_index in options:
                opt = QuestionOption(
                    question_id=question.id,
                    label=label,
                    content=opt_content,
                    is_correct=is_correct,
                    order_index=order_index,
                )
                self.db.add(opt)
                option_models.append(opt)
        else:
            existing = await self.get_options_for_questions([question.id])
            option_models = existing.get(question.id, [])

        await self.db.commit()
        await self.db.refresh(question)
        for opt in option_models:
            await self.db.refresh(opt)
        return question, option_models

    async def is_question_in_use(self, question_id: UUID) -> bool:
        """Check whether the question is linked to any exam."""
        stmt = select(ExamQuestion.exam_id).where(ExamQuestion.question_id == question_id).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def delete_question(self, question: Question) -> None:
        """Delete a question (cascades to question_options)."""
        await self.db.delete(question)
        await self.db.commit()
