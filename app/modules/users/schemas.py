"""Users request and response schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class UserProfileResponse(BaseModel):
    """Current user profile details."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    full_name: str
    email: str
    avatar_url: str | None = None
    role: str
    created_at: datetime


class ChangePasswordRequest(BaseModel):
    """Payload for changing authenticated user's password."""

    current_password: str = Field(..., min_length=1, description="Mật khẩu hiện tại")
    new_password: str = Field(..., min_length=1, description="Mật khẩu mới")


class AdminUserItem(BaseModel):
    """Summary item for users list in Admin portal."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    full_name: str
    email: str
    avatar_url: str | None = None
    role: str
    is_verified: bool
    is_locked: bool
    enrolled_courses_count: int = 0
    created_at: datetime


class AdminUserDetail(AdminUserItem):
    """Detailed summary of a student for Admin student detail view (11.4d)."""

    completed_courses_count: int = 0
    total_study_hours: float = 0.0
    total_attempts_count: int = 0
    total_spent_amount: int = 0


class AdminStudentEnrollmentItem(BaseModel):
    """Student enrolled course and progress item for Admin detail view (11.4e)."""

    model_config = ConfigDict(from_attributes=True)

    course_id: UUID
    course_title: str
    thumbnail_url: str | None = None
    course_status: str
    source: str
    progress_percent: float = 0.0
    completed_lessons: int = 0
    total_lessons: int = 0
    last_lesson_id: UUID | None = None
    last_lesson_title: str | None = None
    enrolled_at: datetime
    last_watched_at: datetime | None = None


class AdminStudentAttemptItem(BaseModel):
    """Student exam/exercise attempt history item for Admin detail view (11.4f)."""

    model_config = ConfigDict(from_attributes=True)

    attempt_id: UUID
    exam_id: UUID
    exam_title: str
    exam_type: str
    course_id: UUID | None = None
    course_title: str | None = None
    lesson_id: UUID | None = None
    lesson_title: str | None = None
    attempt_number: int
    score: int | None = None
    max_score: int
    passing_score: int
    is_passed: bool | None = None
    status: str
    started_at: datetime
    submitted_at: datetime | None = None


class AdminStudentOrderItem(BaseModel):
    """Student purchase order history item for Admin detail view (11.4g)."""

    model_config = ConfigDict(from_attributes=True)

    order_id: UUID
    order_code: str
    course_id: UUID
    course_title: str
    amount: int
    status: str
    transaction_id: str | None = None
    failure_reason: str | None = None
    paid_at: datetime | None = None
    expires_at: datetime
    created_at: datetime


class AdminUserQueryParams(BaseModel):
    """Query parameters for admin users listing."""

    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)
    search: str | None = None
    status: Literal["active", "locked", "unverified"] | None = None


class LockUserResponse(BaseModel):
    """Response payload when locking/unlocking a user."""

    model_config = ConfigDict(from_attributes=True)

    message: str
    user_id: UUID
    is_locked: bool
