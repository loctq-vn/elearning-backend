"""Users data access layer."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.schema import (
    AttemptStatus,
    Course,
    Enrollment,
    Exam,
    ExerciseAttempt,
    Lesson,
    LessonProgress,
    Order,
    OrderStatus,
    RefreshToken,
    User,
    UserRole,
)


class UsersRepository:
    """Repository handling database operations for users and credentials."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_by_id(self, user_id: UUID) -> User | None:
        """Fetch a non-deleted user by primary key."""
        stmt = select(User).where(User.id == user_id, User.deleted_at.is_(None))
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def update_profile(
        self,
        user_id: UUID,
        full_name: str | None = None,
        avatar_url: str | None = None,
    ) -> User:
        """Update full_name and/or avatar_url for a given user."""
        values: dict[str, object] = {"updated_at": func.now()}
        if full_name is not None:
            values["full_name"] = full_name
        if avatar_url is not None:
            values["avatar_url"] = avatar_url

        stmt = (
            update(User)
            .where(User.id == user_id, User.deleted_at.is_(None))
            .values(**values)
            .returning(User)
        )
        result = await self.db.execute(stmt)
        user = result.scalar_one()
        return user

    async def update_password(self, user_id: UUID, password_hash: str) -> None:
        """Update password hash for a given user."""
        stmt = (
            update(User)
            .where(User.id == user_id, User.deleted_at.is_(None))
            .values(password_hash=password_hash, updated_at=func.now())
        )
        await self.db.execute(stmt)

    @staticmethod
    def _enrolled_courses_count_expr():
        """Scalar subquery counting enrollments per user row."""
        enrollment_count_subquery = (
            select(func.count(Enrollment.id))
            .where(Enrollment.user_id == User.id)
            .correlate(User)
            .scalar_subquery()
        )
        return func.coalesce(enrollment_count_subquery, 0).label("enrolled_courses_count")

    async def get_student_for_admin(self, user_id: UUID) -> tuple[User, int] | None:
        """Fetch a non-deleted student user with enrolled courses count for admin detail view."""
        query = (
            select(User, self._enrolled_courses_count_expr())
            .where(
                User.id == user_id,
                User.role == UserRole.STUDENT,
                User.deleted_at.is_(None),
            )
        )
        result = await self.db.execute(query)
        row = result.one_or_none()
        if row is None:
            return None
        return row[0], int(row[1])

    async def student_exists_for_admin(self, user_id: UUID) -> bool:
        """Return True if a non-deleted student account exists for the given ID."""
        stmt = select(User.id).where(
            User.id == user_id,
            User.role == UserRole.STUDENT,
            User.deleted_at.is_(None),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def get_student_detail_stats(self, user_id: UUID) -> dict[str, Any]:
        """Fetch summary KPI stats for a student's admin detail view."""
        completed_courses_stmt = select(func.count(Enrollment.id)).where(
            Enrollment.user_id == user_id,
            Enrollment.progress_percent >= 100.0,
        )
        completed_courses_count = (await self.db.execute(completed_courses_stmt)).scalar() or 0

        study_seconds_stmt = select(
            func.coalesce(func.sum(LessonProgress.watch_position_seconds), 0.0)
        ).where(LessonProgress.user_id == user_id)
        total_seconds = (await self.db.execute(study_seconds_stmt)).scalar() or 0.0

        attempts_stmt = select(func.count(ExerciseAttempt.id)).where(
            ExerciseAttempt.student_id == user_id
        )
        total_attempts_count = (await self.db.execute(attempts_stmt)).scalar() or 0

        spent_stmt = select(func.coalesce(func.sum(Order.amount), 0)).where(
            Order.user_id == user_id,
            Order.status == OrderStatus.PAID,
        )
        total_spent_amount = (await self.db.execute(spent_stmt)).scalar() or 0

        return {
            "completed_courses_count": int(completed_courses_count),
            "total_study_hours": round(float(total_seconds) / 3600.0, 1),
            "total_attempts_count": int(total_attempts_count),
            "total_spent_amount": int(total_spent_amount),
        }

    async def list_student_enrollments_for_admin(
        self,
        user_id: UUID,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        """List paginated course enrollments and learning progress for a student."""
        count_stmt = select(func.count(Enrollment.id)).where(Enrollment.user_id == user_id)
        total = int((await self.db.execute(count_stmt)).scalar() or 0)

        total_lessons_subq = (
            select(
                Lesson.course_id.label("course_id"),
                func.count(Lesson.id).label("total_lessons"),
            )
            .group_by(Lesson.course_id)
            .subquery()
        )
        progress_subq = (
            select(
                Lesson.course_id.label("course_id"),
                func.count(LessonProgress.id)
                .filter(LessonProgress.is_completed.is_(True))
                .label("completed_lessons"),
                func.max(LessonProgress.updated_at).label("last_watched_at"),
            )
            .join(Lesson, Lesson.id == LessonProgress.lesson_id)
            .where(LessonProgress.user_id == user_id)
            .group_by(Lesson.course_id)
            .subquery()
        )

        stmt = (
            select(
                Enrollment,
                Course,
                Lesson.title.label("last_lesson_title"),
                func.coalesce(total_lessons_subq.c.total_lessons, 0).label("total_lessons"),
                func.coalesce(progress_subq.c.completed_lessons, 0).label("completed_lessons"),
                progress_subq.c.last_watched_at.label("last_watched_at"),
            )
            .join(Course, Course.id == Enrollment.course_id)
            .outerjoin(Lesson, Lesson.id == Enrollment.last_lesson_id)
            .outerjoin(total_lessons_subq, total_lessons_subq.c.course_id == Enrollment.course_id)
            .outerjoin(progress_subq, progress_subq.c.course_id == Enrollment.course_id)
            .where(Enrollment.user_id == user_id)
            .order_by(Enrollment.enrolled_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = (await self.db.execute(stmt)).all()

        items: list[dict[str, Any]] = []
        for enrollment, course, last_lesson_title, total_lessons, completed_lessons, last_watched_at in rows:
            course_status = (
                course.status.value if hasattr(course.status, "value") else str(course.status)
            )
            items.append(
                {
                    "course_id": course.id,
                    "course_title": course.title,
                    "thumbnail_url": course.thumbnail_url,
                    "course_status": course_status,
                    "source": enrollment.source,
                    "progress_percent": round(float(enrollment.progress_percent), 1),
                    "completed_lessons": int(completed_lessons or 0),
                    "total_lessons": int(total_lessons or 0),
                    "last_lesson_id": enrollment.last_lesson_id,
                    "last_lesson_title": last_lesson_title,
                    "enrolled_at": enrollment.enrolled_at,
                    "last_watched_at": last_watched_at,
                }
            )
        return items, total

    async def list_student_attempts_for_admin(
        self,
        user_id: UUID,
        *,
        page: int = 1,
        page_size: int = 20,
        course_id: UUID | None = None,
        status: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """List paginated exam/exercise attempts for a student."""
        resolved_course_id = func.coalesce(Exam.course_id, Lesson.course_id)
        conditions: list[Any] = [ExerciseAttempt.student_id == user_id]
        if course_id is not None:
            conditions.append(resolved_course_id == course_id)
        if status is not None:
            conditions.append(ExerciseAttempt.status == AttemptStatus(status))

        count_stmt = (
            select(func.count(ExerciseAttempt.id))
            .join(Exam, Exam.id == ExerciseAttempt.exam_id)
            .outerjoin(Lesson, Lesson.id == Exam.lesson_id)
            .where(*conditions)
        )
        total = int((await self.db.execute(count_stmt)).scalar() or 0)

        stmt = (
            select(
                ExerciseAttempt,
                Exam,
                resolved_course_id.label("resolved_course_id"),
                Course.title.label("course_title"),
                Lesson.title.label("lesson_title"),
            )
            .join(Exam, Exam.id == ExerciseAttempt.exam_id)
            .outerjoin(Lesson, Lesson.id == Exam.lesson_id)
            .outerjoin(Course, Course.id == resolved_course_id)
            .where(*conditions)
            .order_by(ExerciseAttempt.started_at.desc(), ExerciseAttempt.attempt_number.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = (await self.db.execute(stmt)).all()

        items: list[dict[str, Any]] = []
        for attempt, exam, exam_course_id, course_title, lesson_title in rows:
            exam_type = (
                exam.exam_type.value if hasattr(exam.exam_type, "value") else str(exam.exam_type)
            )
            attempt_status = (
                attempt.status.value if hasattr(attempt.status, "value") else str(attempt.status)
            )
            items.append(
                {
                    "attempt_id": attempt.id,
                    "exam_id": exam.id,
                    "exam_title": exam.title,
                    "exam_type": exam_type,
                    "course_id": exam_course_id,
                    "course_title": course_title,
                    "lesson_id": exam.lesson_id,
                    "lesson_title": lesson_title,
                    "attempt_number": attempt.attempt_number,
                    "score": attempt.score,
                    "max_score": attempt.max_score,
                    "passing_score": exam.passing_score,
                    "is_passed": attempt.is_passed,
                    "status": attempt_status,
                    "started_at": attempt.started_at,
                    "submitted_at": attempt.submitted_at,
                }
            )
        return items, total

    async def list_student_orders_for_admin(
        self,
        user_id: UUID,
        *,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """List paginated purchase orders for a student."""
        conditions: list[Any] = [Order.user_id == user_id]
        if status is not None:
            conditions.append(Order.status == OrderStatus(status))

        count_stmt = select(func.count(Order.id)).where(*conditions)
        total = int((await self.db.execute(count_stmt)).scalar() or 0)

        stmt = (
            select(Order, Course.title.label("course_title"))
            .join(Course, Course.id == Order.course_id)
            .where(*conditions)
            .order_by(Order.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = (await self.db.execute(stmt)).all()

        items: list[dict[str, Any]] = []
        for order, course_title in rows:
            order_status = (
                order.status.value if hasattr(order.status, "value") else str(order.status)
            )
            items.append(
                {
                    "order_id": order.id,
                    "order_code": order.order_code,
                    "course_id": order.course_id,
                    "course_title": course_title,
                    "amount": order.amount,
                    "status": order_status,
                    "transaction_id": order.transaction_id,
                    "failure_reason": order.failure_reason,
                    "paid_at": order.paid_at,
                    "expires_at": order.expires_at,
                    "created_at": order.created_at,
                }
            )
        return items, total

    async def list_users_for_admin(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        status: str | None = None,
    ) -> tuple[list[tuple[User, int]], int]:
        """List student users with pagination, filters, and enrolled courses count."""
        conditions = [
            User.deleted_at.is_(None),
            User.role == UserRole.STUDENT,
        ]

        if search:
            search_pattern = f"%{search.strip()}%"
            conditions.append(
                or_(
                    User.full_name.ilike(search_pattern),
                    User.email.ilike(search_pattern),
                )
            )

        if status == "active":
            conditions.extend([User.is_verified.is_(True), User.is_locked.is_(False)])
        elif status == "locked":
            conditions.append(User.is_locked.is_(True))
        elif status == "unverified":
            conditions.append(User.is_verified.is_(False))

        # Count total records matching filters
        count_stmt = select(func.count(User.id)).where(*conditions)
        total = (await self.db.execute(count_stmt)).scalar() or 0

        # Query paginated results
        query = (
            select(User, self._enrolled_courses_count_expr())
            .where(*conditions)
            .order_by(User.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await self.db.execute(query)
        rows = result.all()
        items = [(row[0], int(row[1])) for row in rows]
        return items, total

    async def set_lock_status(self, user_id: UUID, is_locked: bool) -> User | None:
        """Update is_locked status of a user."""
        stmt = (
            update(User)
            .where(User.id == user_id, User.deleted_at.is_(None))
            .values(is_locked=is_locked, updated_at=func.now())
            .returning(User)
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def revoke_all_user_tokens(self, user_id: UUID) -> None:
        """Revoke all active refresh tokens for the given user."""
        stmt = (
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=func.now())
        )
        await self.db.execute(stmt)
