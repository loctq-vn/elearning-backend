"""Questions business logic layer (Contract 08 §6.5; Doc 09)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.schemas import PaginatedResponse, build_paginated_response
from app.db.models.schema import (
    Difficulty,
    Question,
    QuestionOption,
    QuestionType,
    User,
)
from app.modules.questions.repository import QuestionRepository
from app.modules.questions.schemas import (
    AdminQuestionOptionOut,
    QuestionCreateIn,
    QuestionDeleteResponse,
    QuestionItemOut,
    QuestionOptionIn,
    QuestionUpdateIn,
)

_OPTION_KEY_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3}


def parse_answer_keys(
    question_type: QuestionType,
    raw_answer: str | list[str] | None,
) -> set[str]:
    """Parse correct_answer from string, JSON array string, or list of strings."""
    if raw_answer is None:
        return set()

    if isinstance(raw_answer, list):
        tokens = [str(item).strip().upper() for item in raw_answer if str(item).strip()]
    else:
        text = raw_answer.strip()
        if not text:
            return set()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="Đáp án đúng dạng mảng JSON không hợp lệ.",
                    details={"correct_answer": ["Định dạng JSON không hợp lệ"]},
                ) from exc
            if not isinstance(parsed, list):
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="Đáp án đúng phải là danh sách chuỗi.",
                    details={"correct_answer": ["Phải là mảng chuỗi"]},
                )
            tokens = [str(item).strip().upper() for item in parsed if str(item).strip()]
        elif "," in text:
            tokens = [part.strip().upper() for part in text.split(",") if part.strip()]
        else:
            tokens = [text.upper()]

    if question_type == QuestionType.TRUE_FALSE:
        normalized: set[str] = set()
        for token in tokens:
            if token == "TRUE":
                normalized.add("A")
            elif token == "FALSE":
                normalized.add("B")
            else:
                normalized.add(token)
        return normalized

    return set(tokens)


def _validate_and_build_options(
    question_type: QuestionType,
    options: Sequence[QuestionOptionIn] | None,
    correct_answer: str | list[str] | None,
) -> list[tuple[str, str, bool, int]]:
    """Validate option/answer rules by question type and convert to DB tuples."""
    if question_type == QuestionType.ESSAY:
        if options:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Câu hỏi tự luận không được có phương án lựa chọn.",
                details={"options": ["Tự luận không dùng options"]},
            )
        if correct_answer is not None and str(correct_answer).strip() != "":
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Câu hỏi tự luận không có đáp án cố định.",
                details={"correct_answer": ["Tự luận để null"]},
            )
        return []

    if not options:
        raise AppError(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Câu hỏi trắc nghiệm bắt buộc phải có các phương án trả lời.",
            details={"options": ["Thiếu phương án trả lời"]},
        )

    keys = [opt.key for opt in options]
    if len(set(keys)) != len(keys):
        raise AppError(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Các phương án trả lời không được trùng key.",
            details={"options": ["Key phương án bị trùng"]},
        )

    if question_type == QuestionType.TRUE_FALSE:
        if len(options) != 2 or set(keys) != {"A", "B"}:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Câu hỏi đúng/sai phải có đúng 2 phương án A và B.",
                details={"options": ["Cần đúng 2 phương án A và B"]},
            )
    elif len(options) < 2 or len(options) > 4:
        raise AppError(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Câu hỏi trắc nghiệm phải có từ 2 đến 4 phương án.",
            details={"options": ["Số phương án phải từ 2 đến 4"]},
        )

    correct_keys = parse_answer_keys(question_type, correct_answer)
    if not correct_keys:
        raise AppError(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Câu hỏi trắc nghiệm bắt buộc phải có đáp án đúng.",
            details={"correct_answer": ["Thiếu đáp án đúng"]},
        )

    if question_type in (QuestionType.SINGLE_CHOICE, QuestionType.TRUE_FALSE) and len(correct_keys) != 1:
        raise AppError(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Loại câu hỏi này chỉ được phép có đúng 1 đáp án đúng.",
            details={"correct_answer": ["Chỉ được chọn 1 đáp án đúng"]},
        )

    unknown_keys = correct_keys - set(keys)
    if unknown_keys:
        raise AppError(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Đáp án đúng phải nằm trong danh sách phương án.",
            details={"correct_answer": [f"Key không tồn tại trong options: {sorted(unknown_keys)}"]},
        )

    sorted_options = sorted(options, key=lambda item: _OPTION_KEY_ORDER.get(item.key, 99))
    return [
        (opt.key, opt.content, opt.key in correct_keys, idx)
        for idx, opt in enumerate(sorted_options)
    ]


def _derive_correct_answer(
    question_type: QuestionType,
    options: Sequence[QuestionOption],
) -> str | list[str] | None:
    """Reconstruct API-facing correct_answer from persisted QuestionOption rows."""
    if question_type == QuestionType.ESSAY:
        return None
    correct_keys = [
        (opt.label or chr(ord("A") + opt.order_index))
        for opt in sorted(options, key=lambda item: item.order_index)
        if opt.is_correct
    ]
    if question_type == QuestionType.MULTIPLE_CHOICE:
        return correct_keys
    return correct_keys[0] if correct_keys else None


def _to_question_out(
    question: Question,
    options: Sequence[QuestionOption],
) -> QuestionItemOut:
    ordered = sorted(options, key=lambda item: item.order_index)
    option_outs = [
        AdminQuestionOptionOut(
            id=opt.id,
            key=opt.label or chr(ord("A") + opt.order_index),
            content=opt.content,
            is_correct=opt.is_correct,
        )
        for opt in ordered
    ]
    return QuestionItemOut(
        id=question.id,
        type=question.question_type,
        content=question.content,
        options=option_outs,
        correct_answer=_derive_correct_answer(question.question_type, ordered),
        explanation=question.explanation,
        difficulty=question.difficulty,
        lesson_id=question.lesson_id,
        course_id=question.course_id,
        theory_timestamp=question.theory_timestamp,
        created_at=question.created_at,
        updated_at=question.updated_at,
    )


class QuestionService:
    """Business service for Admin Question Bank management."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = QuestionRepository(db)

    async def _resolve_lesson_course(self, lesson_id: UUID | None) -> UUID | None:
        if lesson_id is None:
            return None
        lesson = await self.repo.get_lesson(lesson_id)
        if not lesson:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Bài giảng không tồn tại.",
            )
        return lesson.course_id

    async def list_questions(
        self,
        *,
        page: int,
        page_size: int,
        question_type: QuestionType | None,
        difficulty: Difficulty | None,
        lesson_id: UUID | None,
        search: str | None,
    ) -> PaginatedResponse[QuestionItemOut]:
        """List questions paginated with optional filtering (§6.5a)."""
        questions, total = await self.repo.list_questions(
            page=page,
            page_size=page_size,
            question_type=question_type,
            difficulty=difficulty,
            lesson_id=lesson_id,
            search=search,
        )
        options_map = await self.repo.get_options_for_questions([q.id for q in questions])
        items = [_to_question_out(q, options_map.get(q.id, [])) for q in questions]
        return build_paginated_response(items, total=total, page=page, page_size=page_size)

    async def create_question(
        self, payload: QuestionCreateIn, current_user: User
    ) -> QuestionItemOut:
        """Create a new question with options in the question bank (§6.5b)."""
        option_tuples = _validate_and_build_options(
            payload.type, payload.options, payload.correct_answer
        )
        course_id = await self._resolve_lesson_course(payload.lesson_id)
        question, options = await self.repo.create_question(
            content=payload.content,
            question_type=payload.type,
            explanation=payload.explanation,
            difficulty=payload.difficulty,
            lesson_id=payload.lesson_id,
            course_id=course_id,
            theory_timestamp=payload.theory_timestamp,
            created_by=current_user.id,
            options=option_tuples,
        )
        return _to_question_out(question, options)

    async def update_question(
        self, question_id: UUID, payload: QuestionUpdateIn
    ) -> QuestionItemOut:
        """Update an existing question and its options (§6.5c)."""
        question = await self.repo.get_question_by_id(question_id)
        if not question:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Câu hỏi không tồn tại.",
            )

        existing_options = (await self.repo.get_options_for_questions([question.id])).get(
            question.id, []
        )
        fields_set = payload.model_fields_set

        next_type = payload.type if "type" in fields_set and payload.type is not None else question.question_type
        next_content = (
            payload.content if "content" in fields_set and payload.content is not None else question.content
        )
        next_explanation = (
            payload.explanation if "explanation" in fields_set else question.explanation
        )
        next_difficulty = (
            payload.difficulty
            if "difficulty" in fields_set and payload.difficulty is not None
            else question.difficulty
        )
        next_lesson_id = payload.lesson_id if "lesson_id" in fields_set else question.lesson_id
        next_theory_ts = (
            payload.theory_timestamp
            if "theory_timestamp" in fields_set
            else question.theory_timestamp
        )

        # Build merged options and correct_answer when updating partially or fully
        if "options" in fields_set:
            effective_options = payload.options
        else:
            effective_options = [
                QuestionOptionIn(
                    key=(opt.label or chr(ord("A") + opt.order_index)),  # type: ignore[arg-type]
                    content=opt.content,
                )
                for opt in existing_options
            ] or None

        if "correct_answer" in fields_set:
            effective_correct_answer: str | list[str] | None = payload.correct_answer
        else:
            effective_correct_answer = _derive_correct_answer(next_type, existing_options)

        option_tuples: list[tuple[str, str, bool, int]] | None
        if (
            "type" in fields_set
            or "options" in fields_set
            or "correct_answer" in fields_set
        ):
            option_tuples = _validate_and_build_options(
                next_type, effective_options, effective_correct_answer
            )
        else:
            option_tuples = None

        if "lesson_id" in fields_set:
            next_course_id = await self._resolve_lesson_course(next_lesson_id)
        else:
            next_course_id = question.course_id

        updated_question, updated_options = await self.repo.update_question(
            question,
            content=next_content,
            question_type=next_type,
            explanation=next_explanation,
            difficulty=next_difficulty,
            lesson_id=next_lesson_id,
            course_id=next_course_id,
            theory_timestamp=next_theory_ts,
            options=option_tuples,
        )
        return _to_question_out(updated_question, updated_options)

    async def delete_question(self, question_id: UUID) -> QuestionDeleteResponse:
        """Delete a question if it is not referenced by any exam (§6.5d)."""
        question = await self.repo.get_question_by_id(question_id)
        if not question:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Câu hỏi không tồn tại.",
            )

        if await self.repo.is_question_in_use(question_id):
            raise AppError(
                status_code=409,
                code="QUESTION_IN_USE",
                message="Câu hỏi đang được sử dụng trong bộ đề.",
            )

        await self.repo.delete_question(question)
        return QuestionDeleteResponse(message="Đã xóa câu hỏi.", question_id=question_id)
