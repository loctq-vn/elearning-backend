"""Exams, quizzes, and student assessment schemas (Contract 08 §6.1–6.4, §6.6)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.models.schema import AttemptStatus, ExamType, QuestionType

# ── Admin Exam Management (§6.6) ──────────────────────────────────────────────


class ExamCreateIn(BaseModel):
    """Create exam/quiz request schema (Contract 08 §6.6a)."""

    title: str = Field(..., min_length=5, max_length=200)
    lesson_id: UUID | None = None
    course_id: UUID | None = None
    exam_type: ExamType = ExamType.END_LESSON_EXAM
    trigger_timestamp: float | None = Field(default=None, ge=0.0)
    time_limit: int = Field(default=0, ge=0, description="Thời gian giới hạn (phút), 0 = không giới hạn")
    passing_score: int = Field(..., ge=0, le=100)
    max_attempts: int = Field(..., ge=0)
    question_ids: list[UUID] = Field(..., min_length=1)

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 5:
            raise ValueError("Tên đề thi phải có ít nhất 5 ký tự")
        return cleaned


class ExamUpdateIn(BaseModel):
    """Update exam/quiz request schema (Contract 08 §6.6b)."""

    title: str | None = Field(default=None, min_length=5, max_length=200)
    lesson_id: UUID | None = None
    course_id: UUID | None = None
    exam_type: ExamType | None = None
    trigger_timestamp: float | None = Field(default=None, ge=0.0)
    time_limit: int | None = Field(default=None, ge=0)
    passing_score: int | None = Field(default=None, ge=0, le=100)
    max_attempts: int | None = Field(default=None, ge=0)
    question_ids: list[UUID] | None = Field(default=None, min_length=1)

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 5:
            raise ValueError("Tên đề thi phải có ít nhất 5 ký tự")
        return cleaned


class ExamQuestionAdminOut(BaseModel):
    """Linked question summary in admin exam response."""

    question_id: UUID
    order: int
    points: int
    type: QuestionType
    content: str
    theory_timestamp: float | None = None


class AdminExamOut(BaseModel):
    """Admin exam create/update response schema (§6.6)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    lesson_id: UUID | None = None
    course_id: UUID | None = None
    exam_type: ExamType
    trigger_timestamp: float | None = None
    time_limit: int
    passing_score: int
    max_attempts: int
    questions: list[ExamQuestionAdminOut] = Field(default_factory=list)
    total_questions: int
    created_at: datetime
    updated_at: datetime


# ── Student Quiz (§6.1, §6.2) ─────────────────────────────────────────────────


class QuizOptionOut(BaseModel):
    """Student-facing option schema without correctness leak."""

    key: str
    content: str


class QuizQuestionOut(BaseModel):
    """In-video quiz question schema (§6.1)."""

    id: UUID
    type: QuestionType
    content: str
    options: list[QuizOptionOut]
    order: int
    theory_timestamp: float | None = None


class QuizDetailOut(BaseModel):
    """In-video quiz response schema (§6.1)."""

    id: UUID
    questions: list[QuizQuestionOut]
    total_questions: int


class QuizResponseIn(BaseModel):
    """Submit single in-video quiz answer request (§6.2)."""

    quiz_id: UUID
    question_id: UUID
    answer: str = Field(..., min_length=1, max_length=20)
    time_taken: int | None = Field(default=None, ge=0)


class QuizResponseOut(BaseModel):
    """Submit single in-video quiz answer response (§6.2)."""

    correct: bool
    correct_answer: str
    explanation: str | None = None
    theory_timestamp: float | None = None


# ── Student Exercise (§6.3, §6.4) ─────────────────────────────────────────────


class ExerciseQuestionOut(BaseModel):
    """Student-facing exercise question schema (§6.3)."""

    id: UUID
    type: QuestionType
    content: str
    options: list[QuizOptionOut] | None = None
    order: int


class ExerciseDetailOut(BaseModel):
    """End-lesson / end-course exercise response schema (§6.3)."""

    id: UUID
    title: str
    lesson_id: UUID | None = None
    time_limit: int = Field(ge=0, description="Thời gian giới hạn (giây), 0 = không giới hạn")
    passing_score: int
    max_attempts: int
    attempts_used: int
    questions: list[ExerciseQuestionOut]
    total_questions: int


class ExerciseAnswerIn(BaseModel):
    """One question answer inside an exercise submission (§6.4)."""

    question_id: UUID
    answer: str | list[str]


class ExerciseSubmitIn(BaseModel):
    """Exercise submission request schema (§6.4)."""

    answers: list[ExerciseAnswerIn] = Field(..., min_length=1)
    time_spent: int | None = Field(default=None, ge=0)


class AnswerResultOut(BaseModel):
    """Per-question grading feedback (§6.4)."""

    question_id: UUID
    correct: bool | None = None
    correct_answer: str | None = None
    explanation: str | None = None


class ExerciseSubmitOut(BaseModel):
    """Exercise submission response schema (§6.4)."""

    submission_id: UUID
    score: float | None = None
    passed: bool | None = None
    status: AttemptStatus
    attempts_remaining: int
    details: list[AnswerResultOut] | None = None
