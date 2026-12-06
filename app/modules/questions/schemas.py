"""Questions request and response schemas (Contract 08 §6.5)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.models.schema import Difficulty, QuestionType

OptionKey = Literal["A", "B", "C", "D"]


class QuestionOptionIn(BaseModel):
    """Input schema for one multiple-choice / true-false option."""

    key: OptionKey
    content: str = Field(..., min_length=1, max_length=1000)

    @field_validator("content")
    @classmethod
    def strip_content(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Nội dung phương án không được để trống")
        return cleaned


class AdminQuestionOptionOut(BaseModel):
    """Admin-facing option schema including correctness flag."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    key: str
    content: str
    is_correct: bool


class QuestionCreateIn(BaseModel):
    """Create question request schema (Contract 08 §6.5b)."""

    type: QuestionType
    content: str = Field(..., min_length=10, max_length=2000)
    options: list[QuestionOptionIn] | None = None
    correct_answer: str | list[str] | None = None
    explanation: str | None = Field(default=None, max_length=2000)
    difficulty: Difficulty
    lesson_id: UUID | None = None
    theory_timestamp: float | None = Field(default=None, ge=0.0)

    @field_validator("content")
    @classmethod
    def strip_question_content(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 10:
            raise ValueError("Nội dung câu hỏi phải có ít nhất 10 ký tự")
        return cleaned

    @field_validator("explanation")
    @classmethod
    def normalize_explanation(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class QuestionUpdateIn(BaseModel):
    """Update question request schema (Contract 08 §6.5c)."""

    type: QuestionType | None = None
    content: str | None = Field(default=None, min_length=10, max_length=2000)
    options: list[QuestionOptionIn] | None = None
    correct_answer: str | list[str] | None = None
    explanation: str | None = Field(default=None, max_length=2000)
    difficulty: Difficulty | None = None
    lesson_id: UUID | None = None
    theory_timestamp: float | None = Field(default=None, ge=0.0)

    @field_validator("content")
    @classmethod
    def strip_question_content(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 10:
            raise ValueError("Nội dung câu hỏi phải có ít nhất 10 ký tự")
        return cleaned

    @field_validator("explanation")
    @classmethod
    def normalize_explanation(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class QuestionItemOut(BaseModel):
    """Admin question item/detail response schema."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    type: QuestionType
    content: str
    options: list[AdminQuestionOptionOut] = Field(default_factory=list)
    correct_answer: str | list[str] | None = None
    explanation: str | None = None
    difficulty: Difficulty
    lesson_id: UUID | None = None
    course_id: UUID | None = None
    theory_timestamp: float | None = None
    created_at: datetime
    updated_at: datetime


class QuestionDeleteResponse(BaseModel):
    """Delete question response schema."""

    message: str = "Đã xóa câu hỏi."
    question_id: UUID
