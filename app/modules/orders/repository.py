"""Orders data access layer."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.schema import (
    Course,
    CourseStatus,
    Enrollment,
    Order,
    OrderStatus,
    SystemSetting,
)


class OrderRepository:
    """Repository handling orders, enrollments, and order TTL configuration queries."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_published_course(self, course_id: UUID) -> Course | None:
        """Fetch an active, published course."""
        stmt = select(Course).where(
            Course.id == course_id,
            Course.deleted_at.is_(None),
            Course.status == CourseStatus.PUBLISHED,
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_course_title(self, course_id: UUID) -> str | None:
        """Fetch the title of a course regardless of publication status."""
        stmt = select(Course.title).where(Course.id == course_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_enrollment(self, user_id: UUID, course_id: UUID) -> Enrollment | None:
        """Fetch an enrollment record if the student already owns the course."""
        stmt = select(Enrollment).where(
            Enrollment.user_id == user_id,
            Enrollment.course_id == course_id,
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_order_ttl_seconds(self, default: int) -> int:
        """Read ``order_ttl_seconds`` from ``system_settings``, falling back to ``default``."""
        stmt = select(SystemSetting.value).where(SystemSetting.key == "order_ttl_seconds")
        raw_value = (await self.db.execute(stmt)).scalar_one_or_none()
        if isinstance(raw_value, (int, float)) and int(raw_value) > 0:
            return int(raw_value)
        if isinstance(raw_value, str) and raw_value.isdigit() and int(raw_value) > 0:
            return int(raw_value)
        return default

    async def create_order(
        self,
        *,
        order_code: str,
        user_id: UUID,
        course_id: UUID,
        amount: int,
        expires_at: datetime,
    ) -> Order:
        """Insert a new pending order record."""
        order = Order(
            id=uuid4(),
            order_code=order_code,
            user_id=user_id,
            course_id=course_id,
            amount=amount,
            status=OrderStatus.PENDING,
            expires_at=expires_at,
        )
        self.db.add(order)
        await self.db.flush()
        return order

    async def get_by_id(self, order_id: UUID) -> Order | None:
        """Fetch an order by primary key."""
        stmt = select(Order).where(Order.id == order_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_by_order_code_for_update(self, order_code: str) -> Order | None:
        """Fetch an order by ``order_code`` with a row-level ``FOR UPDATE`` lock."""
        stmt = select(Order).where(Order.order_code == order_code).with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def mark_expired_if_pending(self, order_id: UUID, *, now: datetime) -> bool:
        """Transition a single pending order to ``expired`` if past ``expires_at``."""
        stmt = (
            update(Order)
            .where(
                Order.id == order_id,
                Order.status == OrderStatus.PENDING,
                Order.expires_at <= now,
            )
            .values(status=OrderStatus.EXPIRED, updated_at=now)
        )
        result = await self.db.execute(stmt)
        return bool(getattr(result, "rowcount", 0))

    async def mark_cancelled_if_pending(self, order_id: UUID, *, now: datetime) -> bool:
        """Atomically transition a pending order to ``cancelled``."""
        stmt = (
            update(Order)
            .where(
                Order.id == order_id,
                Order.status == OrderStatus.PENDING,
            )
            .values(status=OrderStatus.CANCELLED, updated_at=now)
        )
        result = await self.db.execute(stmt)
        return bool(getattr(result, "rowcount", 0))

    async def create_paid_enrollment_idempotent(self, user_id: UUID, course_id: UUID) -> bool:
        """Insert a paid enrollment once; returns True if newly created."""
        stmt = (
            pg_insert(Enrollment)
            .values(
                id=uuid4(),
                user_id=user_id,
                course_id=course_id,
                source="paid",
            )
            .on_conflict_do_nothing(index_elements=["user_id", "course_id"])
        )
        result = await self.db.execute(stmt)
        return bool(getattr(result, "rowcount", 0))
