"""Exams, quizzes, and automatic grading business services (Contract 08 §6.1–6.4, §6.6; BR-13)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.ai.embeddings import EmbeddingProvider
from app.core.errors import AppError
from app.db.models.schema import (
    AttemptStatus,
    Exam,
    ExamQuestion,
    ExamType,
    Question,
    QuestionOption,
    QuestionType,
    User,
    UserRole,
)
from app.modules.ai.repository import AIRepository
from app.modules.exams.repository import ExamRepository
from app.modules.exams.schemas import (
    AdminExamOut,
    AnswerResultOut,
    ExamCreateIn,
    ExamQuestionAdminOut,
    ExamUpdateIn,
    ExerciseDetailOut,
    ExerciseQuestionOut,
    ExerciseSubmitIn,
    ExerciseSubmitOut,
    QuizDetailOut,
    QuizOptionOut,
    QuizQuestionOut,
    QuizResponseIn,
    QuizResponseOut,
)
from app.modules.questions.service import parse_answer_keys

logger = logging.getLogger(__name__)

_THEORY_PRE_ROLL_SECONDS = 2.5
_IN_VIDEO_ALLOWED_QUESTION_TYPES = {QuestionType.SINGLE_CHOICE, QuestionType.TRUE_FALSE}


def _option_key(option: QuestionOption, fallback_idx: int) -> str:
    return (option.label or chr(ord("A") + fallback_idx)).upper()


def _to_student_options(options: Sequence[QuestionOption]) -> list[QuizOptionOut]:
    ordered = sorted(options, key=lambda item: item.order_index)
    return [
        QuizOptionOut(key=_option_key(opt, idx), content=opt.content)
        for idx, opt in enumerate(ordered)
    ]


def _correct_key_map(options: Sequence[QuestionOption]) -> tuple[dict[str, QuestionOption], set[str]]:
    ordered = sorted(options, key=lambda item: item.order_index)
    by_key: dict[str, QuestionOption] = {}
    correct_keys: set[str] = set()
    for idx, opt in enumerate(ordered):
        key = _option_key(opt, idx)
        by_key[key] = opt
        if opt.is_correct:
            correct_keys.add(key)
    return by_key, correct_keys


class ExamService:
    """Service for Admin exam management and Student quiz/exercise delivery & grading."""

    def __init__(
        self,
        db: AsyncSession,
        *,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> None:
        self.db = db
        self.repo = ExamRepository(db)
        self.embedding_provider = embedding_provider

    async def _validate_exam_scope(
        self,
        *,
        exam_type: ExamType,
        lesson_id: UUID | None,
        course_id: UUID | None,
        trigger_timestamp: float | None,
    ) -> tuple[UUID | None, UUID | None, float | None]:
        """Validate lesson/course linkage and trigger_timestamp constraints."""
        resolved_lesson_id = lesson_id
        resolved_course_id = course_id
        resolved_trigger = trigger_timestamp

        if exam_type in (ExamType.IN_VIDEO_QUIZ, ExamType.END_LESSON_EXAM):
            if resolved_lesson_id is None:
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="Bộ đề gắn bài giảng bắt buộc phải có lesson_id.",
                    details={"lesson_id": ["Trường lesson_id là bắt buộc"]},
                )
            lesson = await self.repo.get_lesson(resolved_lesson_id)
            if not lesson:
                raise AppError(
                    status_code=404,
                    code="NOT_FOUND",
                    message="Bài giảng không tồn tại.",
                )
            if resolved_course_id is None:
                resolved_course_id = lesson.course_id
            elif resolved_course_id != lesson.course_id:
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="lesson_id không thuộc course_id đã chọn.",
                    details={"course_id": ["Không khớp khóa học của bài giảng"]},
                )
        else:
            # END_COURSE_EXAM
            if resolved_course_id is None:
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="Bài kiểm tra cuối khóa bắt buộc phải có course_id.",
                    details={"course_id": ["Trường course_id là bắt buộc"]},
                )
            course = await self.repo.get_course(resolved_course_id)
            if not course:
                raise AppError(
                    status_code=404,
                    code="NOT_FOUND",
                    message="Khóa học không tồn tại.",
                )
            resolved_lesson_id = None

        if exam_type == ExamType.IN_VIDEO_QUIZ:
            if resolved_trigger is None or resolved_trigger < 0:
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="Quiz giữa video bắt buộc phải có trigger_timestamp (>= 0).",
                    details={"trigger_timestamp": ["Bắt buộc với in_video_quiz"]},
                )
        else:
            resolved_trigger = None

        return resolved_lesson_id, resolved_course_id, resolved_trigger

    async def _validate_questions_for_exam(
        self,
        *,
        exam_type: ExamType,
        question_ids: Sequence[UUID],
    ) -> list[Question]:
        """Validate deduplication, existence, and question-type compatibility."""
        if not question_ids:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Bộ đề phải có ít nhất 1 câu hỏi.",
                details={"question_ids": ["Danh sách câu hỏi không được rỗng"]},
            )
        if len(set(question_ids)) != len(question_ids):
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Danh sách câu hỏi trong bộ đề không được trùng lặp.",
                details={"question_ids": ["Có question_id bị trùng"]},
            )

        questions_map = await self.repo.get_questions_by_ids(question_ids)
        missing = [str(qid) for qid in question_ids if qid not in questions_map]
        if missing:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Một hoặc nhiều câu hỏi không tồn tại.",
                details={"missing_question_ids": missing},
            )

        ordered_questions = [questions_map[qid] for qid in question_ids]
        if exam_type == ExamType.IN_VIDEO_QUIZ:
            invalid = [
                str(q.id)
                for q in ordered_questions
                if q.question_type not in _IN_VIDEO_ALLOWED_QUESTION_TYPES
            ]
            if invalid:
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="Quiz giữa video chỉ hỗ trợ câu hỏi single_choice và true_false.",
                    details={"question_ids": [f"Câu hỏi không hợp lệ cho in_video_quiz: {invalid}"]},
                )
        return ordered_questions

    async def _resolve_theory_timestamps(
        self,
        *,
        exam_type: ExamType,
        lesson_id: UUID | None,
        trigger_timestamp: float | None,
        questions: Sequence[Question],
    ) -> dict[UUID, float | None]:
        """Resolve theory_timestamp per Spec 08 §6.6 before opening any DB write transaction."""
        resolved: dict[UUID, float | None] = {q.id: None for q in questions}
        if exam_type != ExamType.IN_VIDEO_QUIZ or lesson_id is None or trigger_timestamp is None:
            return resolved
        if trigger_timestamp <= 0:
            return resolved

        questions_for_search: list[Question] = []
        for q in questions:
            if q.theory_timestamp is not None and 0.0 <= q.theory_timestamp < trigger_timestamp:
                resolved[q.id] = q.theory_timestamp
            else:
                questions_for_search.append(q)

        if not questions_for_search or self.embedding_provider is None:
            return resolved

        runtime_cfg = await AIRepository(self.db).get_runtime_config()
        has_chunks = await self.repo.has_indexed_chunks_before(
            lesson_id=lesson_id,
            trigger_timestamp=trigger_timestamp,
            embedding_version=runtime_cfg.embedding_active_version,
        )
        if not has_chunks:
            return resolved

        for q in questions_for_search:
            query_text = q.content if not q.explanation else f"{q.content}\n{q.explanation}"
            try:
                query_vector = await self.embedding_provider.embed_query(
                    query_text,
                    model=runtime_cfg.embedding_model,
                    dimensions=runtime_cfg.embedding_dim,
                )
                start_time = await self.repo.find_best_theory_start_time(
                    lesson_id=lesson_id,
                    query_embedding=query_vector,
                    trigger_timestamp=trigger_timestamp,
                    embedding_version=runtime_cfg.embedding_active_version,
                )
                if start_time is not None and 0.0 <= start_time < trigger_timestamp:
                    candidate = max(0.0, start_time - _THEORY_PRE_ROLL_SECONDS)
                    if candidate < trigger_timestamp:
                        resolved[q.id] = round(candidate, 2)
            except Exception as exc:
                logger.warning(
                    "Auto theory_timestamp lookup failed for question %s in lesson %s: %s",
                    q.id,
                    lesson_id,
                    exc,
                )

        return resolved

    def _to_admin_exam_out(
        self,
        exam: Exam,
        linked_rows: Sequence[tuple[ExamQuestion, Question, list[QuestionOption]]],
    ) -> AdminExamOut:
        questions_out = [
            ExamQuestionAdminOut(
                question_id=q.id,
                order=eq.order_index,
                points=eq.points,
                type=q.question_type,
                content=q.content,
                theory_timestamp=eq.theory_timestamp,
            )
            for eq, q, _ in linked_rows
        ]
        return AdminExamOut(
            id=exam.id,
            title=exam.title,
            lesson_id=exam.lesson_id,
            course_id=exam.course_id,
            exam_type=exam.exam_type,
            trigger_timestamp=exam.trigger_timestamp,
            time_limit=exam.duration_minutes,
            passing_score=exam.passing_score,
            max_attempts=exam.max_attempts,
            questions=questions_out,
            total_questions=len(questions_out),
            created_at=exam.created_at,
            updated_at=exam.updated_at,
        )

    async def create_exam(self, payload: ExamCreateIn, current_user: User) -> AdminExamOut:
        """Create a new quiz or exercise exam (§6.6a)."""
        lesson_id, course_id, trigger_ts = await self._validate_exam_scope(
            exam_type=payload.exam_type,
            lesson_id=payload.lesson_id,
            course_id=payload.course_id,
            trigger_timestamp=payload.trigger_timestamp,
        )
        ordered_questions = await self._validate_questions_for_exam(
            exam_type=payload.exam_type,
            question_ids=payload.question_ids,
        )
        theory_map = await self._resolve_theory_timestamps(
            exam_type=payload.exam_type,
            lesson_id=lesson_id,
            trigger_timestamp=trigger_ts,
            questions=ordered_questions,
        )

        exam_question_tuples = [
            (q.id, idx + 1, 1, trigger_ts, theory_map.get(q.id))
            for idx, q in enumerate(ordered_questions)
        ]
        exam = await self.repo.create_exam(
            title=payload.title,
            lesson_id=lesson_id,
            course_id=course_id,
            exam_type=payload.exam_type,
            trigger_timestamp=trigger_ts,
            duration_minutes=payload.time_limit,
            passing_score=payload.passing_score,
            max_attempts=payload.max_attempts,
            created_by=current_user.id,
            exam_questions=exam_question_tuples,
        )
        linked = await self.repo.get_exam_questions_with_details(exam.id)
        return self._to_admin_exam_out(exam, linked)

    async def update_exam(self, exam_id: UUID, payload: ExamUpdateIn) -> AdminExamOut:
        """Update an existing quiz or exercise exam (§6.6b)."""
        exam = await self.repo.get_exam_by_id(exam_id)
        if not exam:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Bộ đề không tồn tại.",
            )

        fields_set = payload.model_fields_set
        next_title = payload.title if "title" in fields_set and payload.title is not None else exam.title
        next_type = (
            payload.exam_type
            if "exam_type" in fields_set and payload.exam_type is not None
            else exam.exam_type
        )
        next_lesson_id = payload.lesson_id if "lesson_id" in fields_set else exam.lesson_id
        next_course_id = payload.course_id if "course_id" in fields_set else exam.course_id
        next_trigger_ts = (
            payload.trigger_timestamp if "trigger_timestamp" in fields_set else exam.trigger_timestamp
        )
        next_time_limit = (
            payload.time_limit
            if "time_limit" in fields_set and payload.time_limit is not None
            else exam.duration_minutes
        )
        next_passing_score = (
            payload.passing_score
            if "passing_score" in fields_set and payload.passing_score is not None
            else exam.passing_score
        )
        next_max_attempts = (
            payload.max_attempts
            if "max_attempts" in fields_set and payload.max_attempts is not None
            else exam.max_attempts
        )

        lesson_id, course_id, trigger_ts = await self._validate_exam_scope(
            exam_type=next_type,
            lesson_id=next_lesson_id,
            course_id=next_course_id,
            trigger_timestamp=next_trigger_ts,
        )

        existing_linked = await self.repo.get_exam_questions_with_details(exam.id)
        if "question_ids" in fields_set and payload.question_ids is not None:
            target_q_ids = payload.question_ids
            points_map: dict[UUID, int] = {eq.question_id: eq.points for eq, _, _ in existing_linked}
        else:
            target_q_ids = [q.id for _, q, _ in existing_linked]
            points_map = {eq.question_id: eq.points for eq, _, _ in existing_linked}

        ordered_questions = await self._validate_questions_for_exam(
            exam_type=next_type,
            question_ids=target_q_ids,
        )
        theory_map = await self._resolve_theory_timestamps(
            exam_type=next_type,
            lesson_id=lesson_id,
            trigger_timestamp=trigger_ts,
            questions=ordered_questions,
        )
        exam_question_tuples = [
            (q.id, idx + 1, points_map.get(q.id, 1), trigger_ts, theory_map.get(q.id))
            for idx, q in enumerate(ordered_questions)
        ]

        updated = await self.repo.update_exam(
            exam,
            title=next_title,
            lesson_id=lesson_id,
            course_id=course_id,
            exam_type=next_type,
            trigger_timestamp=trigger_ts,
            duration_minutes=next_time_limit,
            passing_score=next_passing_score,
            max_attempts=next_max_attempts,
            exam_questions=exam_question_tuples,
        )
        linked = await self.repo.get_exam_questions_with_details(updated.id)
        return self._to_admin_exam_out(updated, linked)

    async def _check_student_exam_access(self, exam: Exam, current_user: User) -> None:
        """Verify enrollment (or trial lesson / admin) before delivering assessment content."""
        if current_user.role == UserRole.ADMIN:
            return

        course_id = exam.course_id
        is_trial = False
        if exam.lesson_id is not None:
            lesson = await self.repo.get_lesson(exam.lesson_id)
            if lesson is not None:
                course_id = course_id or lesson.course_id
                is_trial = lesson.is_trial_allowed

        if is_trial:
            return

        if course_id is None or not await self.repo.is_user_enrolled(course_id, current_user.id):
            raise AppError(
                status_code=403,
                code="NOT_ENROLLED",
                message="Vui lòng mua khóa học để truy cập.",
            )

    async def get_quiz(self, quiz_id: UUID, current_user: User) -> QuizDetailOut:
        """Fetch in-video quiz questions without leaking correct answers (§6.1)."""
        exam = await self.repo.get_exam_by_id(quiz_id)
        if not exam or exam.exam_type != ExamType.IN_VIDEO_QUIZ:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Quiz không tồn tại.",
            )

        await self._check_student_exam_access(exam, current_user)
        linked = await self.repo.get_exam_questions_with_details(exam.id)

        questions_out: list[QuizQuestionOut] = []
        for idx, (eq, question, options) in enumerate(linked, start=1):
            theory_ts = eq.theory_timestamp
            if (
                theory_ts is None
                and question.theory_timestamp is not None
                and exam.trigger_timestamp is not None
                and 0.0 <= question.theory_timestamp < exam.trigger_timestamp
            ):
                theory_ts = question.theory_timestamp

            questions_out.append(
                QuizQuestionOut(
                    id=question.id,
                    type=question.question_type,
                    content=question.content,
                    options=_to_student_options(options),
                    order=eq.order_index or idx,
                    theory_timestamp=theory_ts,
                )
            )

        return QuizDetailOut(
            id=exam.id,
            questions=questions_out,
            total_questions=len(questions_out),
        )

    async def submit_quiz_response(
        self, payload: QuizResponseIn, current_user: User
    ) -> QuizResponseOut:
        """Grade a single in-video quiz question response immediately (§6.2)."""
        exam = await self.repo.get_exam_by_id(payload.quiz_id)
        if not exam or exam.exam_type != ExamType.IN_VIDEO_QUIZ:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Quiz không tồn tại.",
            )

        await self._check_student_exam_access(exam, current_user)
        linked = await self.repo.get_exam_questions_with_details(exam.id)
        match = next((row for row in linked if row[1].id == payload.question_id), None)
        if match is None:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Câu hỏi không thuộc quiz này.",
            )

        eq, question, options = match
        by_key, correct_keys = _correct_key_map(options)
        if not correct_keys:
            raise AppError(
                status_code=500,
                code="INTERNAL_ERROR",
                message="Câu hỏi chưa được cấu hình đáp án đúng.",
            )

        chosen_keys = parse_answer_keys(question.question_type, payload.answer)
        if len(chosen_keys) != 1:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Đáp án quiz phải là một lựa chọn hợp lệ.",
                details={"answer": ["Chỉ chọn 1 phương án"]},
            )
        chosen_key = next(iter(chosen_keys))
        if chosen_key not in by_key:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Phương án lựa chọn không tồn tại trong câu hỏi.",
                details={"answer": [f"Phương án '{chosen_key}' không hợp lệ"]},
            )

        is_correct = chosen_keys == correct_keys
        points_awarded = eq.points if is_correct else 0
        chosen_option = by_key[chosen_key]

        await self.repo.record_quiz_response(
            quiz_id=exam.id,
            student_id=current_user.id,
            question_id=question.id,
            selected_option_ids=[str(chosen_option.id)],
            is_correct=is_correct,
            points_awarded=points_awarded,
        )

        theory_ts = eq.theory_timestamp
        if (
            theory_ts is None
            and question.theory_timestamp is not None
            and exam.trigger_timestamp is not None
            and 0.0 <= question.theory_timestamp < exam.trigger_timestamp
        ):
            theory_ts = question.theory_timestamp

        correct_key = min(correct_keys)
        return QuizResponseOut(
            correct=is_correct,
            correct_answer=correct_key,
            explanation=question.explanation,
            theory_timestamp=theory_ts,
        )

    async def get_exercise(self, exercise_id: UUID, current_user: User) -> ExerciseDetailOut:
        """Fetch end-lesson / end-course exercise questions without leaking answers (§6.3)."""
        exam = await self.repo.get_exam_by_id(exercise_id)
        if not exam or exam.exam_type == ExamType.IN_VIDEO_QUIZ:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Bài tập không tồn tại.",
            )

        await self._check_student_exam_access(exam, current_user)
        linked = await self.repo.get_exam_questions_with_details(exam.id)
        attempts_used = await self.repo.count_submitted_attempts(exam.id, current_user.id)

        questions_out: list[ExerciseQuestionOut] = []
        for idx, (eq, question, options) in enumerate(linked, start=1):
            student_options = (
                None
                if question.question_type == QuestionType.ESSAY
                else _to_student_options(options)
            )
            questions_out.append(
                ExerciseQuestionOut(
                    id=question.id,
                    type=question.question_type,
                    content=question.content,
                    options=student_options,
                    order=eq.order_index or idx,
                )
            )

        return ExerciseDetailOut(
            id=exam.id,
            title=exam.title,
            lesson_id=exam.lesson_id,
            time_limit=exam.duration_minutes * 60,
            passing_score=exam.passing_score,
            max_attempts=exam.max_attempts,
            attempts_used=attempts_used,
            questions=questions_out,
            total_questions=len(questions_out),
        )

    async def submit_exercise(
        self,
        exercise_id: UUID,
        payload: ExerciseSubmitIn,
        current_user: User,
    ) -> ExerciseSubmitOut:
        """Validate, grade, and persist a student's exercise submission atomically (§6.4; BR-13)."""
        exam = await self.repo.get_exam_by_id(exercise_id)
        if not exam or exam.exam_type == ExamType.IN_VIDEO_QUIZ:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Bài tập không tồn tại.",
            )

        await self._check_student_exam_access(exam, current_user)
        linked = await self.repo.get_exam_questions_with_details(exam.id)
        if not linked:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Bài tập chưa có câu hỏi.",
            )

        existing_numbers = await self.repo.get_attempt_numbers_for_update(exam.id, current_user.id)
        attempts_used = len(existing_numbers)
        if exam.max_attempts > 0 and attempts_used >= exam.max_attempts:
            raise AppError(
                status_code=403,
                code="MAX_ATTEMPTS_REACHED",
                message="Đã hết số lần làm bài.",
            )

        answers_by_qid: dict[UUID, str | list[str]] = {}
        for ans in payload.answers:
            if ans.question_id in answers_by_qid:
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="Danh sách câu trả lời chứa câu hỏi bị trùng lặp.",
                    details={"answers": [f"Trùng question_id {ans.question_id}"]},
                )
            answers_by_qid[ans.question_id] = ans.answer

        expected_qids = {q.id for _, q, _ in linked}
        missing_qids = expected_qids - set(answers_by_qid.keys())
        if missing_qids:
            raise AppError(
                status_code=400,
                code="INCOMPLETE_ANSWERS",
                message="Vui lòng trả lời đầy đủ tất cả câu hỏi trước khi nộp.",
                details={"missing_question_ids": [str(qid) for qid in missing_qids]},
            )

        unknown_qids = set(answers_by_qid.keys()) - expected_qids
        if unknown_qids:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Tồn tại câu hỏi không thuộc bài tập này.",
                details={"unknown_question_ids": [str(qid) for qid in unknown_qids]},
            )

        has_essay = False
        max_score = 0
        earned_points = 0
        answer_rows: list[tuple[UUID, list[str] | None, str | None, bool | None, int]] = []
        details: list[AnswerResultOut] = []

        for eq, question, options in linked:
            max_score += eq.points
            raw_answer = answers_by_qid[question.id]

            if question.question_type == QuestionType.ESSAY:
                has_essay = True
                if not isinstance(raw_answer, str):
                    raise AppError(
                        status_code=400,
                        code="VALIDATION_ERROR",
                        message="Câu trả lời tự luận phải là chuỗi văn bản.",
                        details={"answers": [f"question_id {question.id} phải là chuỗi"]},
                    )
                essay_text = raw_answer.strip()
                if len(essay_text) < 10 or len(essay_text) > 5000:
                    raise AppError(
                        status_code=400,
                        code="VALIDATION_ERROR",
                        message="Câu trả lời tự luận phải từ 10 đến 5000 ký tự.",
                        details={"answers": [f"question_id {question.id} độ dài 10–5000 ký tự"]},
                    )
                answer_rows.append((question.id, None, essay_text, None, 0))
                continue

            by_key, correct_keys = _correct_key_map(options)
            chosen_keys = parse_answer_keys(question.question_type, raw_answer)
            if not chosen_keys:
                raise AppError(
                    status_code=400,
                    code="INCOMPLETE_ANSWERS",
                    message="Vui lòng chọn đáp án cho tất cả câu hỏi trắc nghiệm.",
                    details={"answers": [f"Thiếu đáp án cho {question.id}"]},
                )
            if (
                question.question_type in (QuestionType.SINGLE_CHOICE, QuestionType.TRUE_FALSE)
                and len(chosen_keys) != 1
            ):
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="Câu hỏi chọn một đáp án chỉ được phép chọn 1 phương án.",
                    details={"answers": [f"question_id {question.id} chỉ chọn 1 đáp án"]},
                )
            unknown_keys = chosen_keys - set(by_key.keys())
            if unknown_keys:
                raise AppError(
                    status_code=400,
                    code="VALIDATION_ERROR",
                    message="Phương án trả lời không hợp lệ.",
                    details={"answers": [f"Key không hợp lệ: {sorted(unknown_keys)}"]},
                )

            selected_ids = [str(by_key[k].id) for k in sorted(chosen_keys)]
            is_correct = chosen_keys == correct_keys
            awarded = eq.points if is_correct else 0
            earned_points += awarded
            answer_rows.append((question.id, selected_ids, None, is_correct, awarded))
            details.append(
                AnswerResultOut(
                    question_id=question.id,
                    correct=is_correct,
                    correct_answer=",".join(sorted(correct_keys)),
                    explanation=question.explanation,
                )
            )

        if has_essay:
            attempt_status = AttemptStatus.PENDING_GRADING
            final_score: int | None = None
            is_passed: bool | None = None
            out_details: list[AnswerResultOut] | None = None
        else:
            attempt_status = AttemptStatus.GRADED
            final_score = round((earned_points / max_score) * 100) if max_score > 0 else 100
            is_passed = final_score >= exam.passing_score
            out_details = details

        next_attempt_number = (max(existing_numbers) + 1) if existing_numbers else 1
        submitted_at = datetime.now(timezone.utc)
        started_at = (
            submitted_at - timedelta(seconds=payload.time_spent)
            if payload.time_spent is not None
            else submitted_at
        )

        try:
            attempt = await self.repo.create_submitted_attempt(
                exam_id=exam.id,
                student_id=current_user.id,
                attempt_number=next_attempt_number,
                score=final_score,
                max_score=max_score,
                is_passed=is_passed,
                status=attempt_status,
                started_at=started_at,
                submitted_at=submitted_at,
                answers=answer_rows,
            )
        except IntegrityError as exc:
            await self.db.rollback()
            raise AppError(
                status_code=409,
                code="ALREADY_SUBMITTED",
                message="Bài tập đã được nộp trước đó.",
            ) from exc

        attempts_remaining = (
            max(0, exam.max_attempts - next_attempt_number) if exam.max_attempts > 0 else 0
        )

        return ExerciseSubmitOut(
            submission_id=attempt.id,
            score=float(final_score) if final_score is not None else None,
            passed=is_passed,
            status=attempt_status,
            attempts_remaining=attempts_remaining,
            details=out_details,
        )
