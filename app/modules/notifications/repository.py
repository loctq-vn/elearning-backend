"""Notifications data access layer (Doc 09 notifications; Doc 08 §10)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.schema import Notification, NotificationType, User, UserRole


class NotificationRepository:
    """Repository handling database operations for in-app notifications."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    @staticmethod
    def _visibility_filter(user_id: UUID):
        return or_(Notification.user_id == user_id, Notification.user_id.is_(None))

    async def count_unread(self, user_id: UUID) -> int:
        """Count unread notifications visible to the given user."""
        stmt = select(func.count(Notification.id)).where(
            self._visibility_filter(user_id),
            Notification.is_read.is_(False),
        )
        result = await self.db.execute(stmt)
        return int(result.scalar_one() or 0)

    async def list_for_user(
        self,
        user_id: UUID,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Notification], int]:
        """Fetch paginated notifications visible to the user, newest first."""
        visibility = self._visibility_filter(user_id)

        count_stmt = select(func.count(Notification.id)).where(visibility)
        total = int((await self.db.execute(count_stmt)).scalar_one() or 0)

        offset = (page - 1) * page_size
        items_stmt = (
            select(Notification)
            .where(visibility)
            .order_by(Notification.created_at.desc(), Notification.id.desc())
            .offset(offset)
            .limit(page_size)
        )
        items = list((await self.db.execute(items_stmt)).scalars().all())
        return items, total

    async def get_by_id(self, notification_id: UUID) -> Notification | None:
        """Fetch a single notification by its primary key."""
        stmt = select(Notification).where(Notification.id == notification_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def mark_as_read(self, notification: Notification) -> Notification:
        """Mark a notification as read (idempotent)."""
        if not notification.is_read:
            notification.is_read = True
            await self.db.flush()
        return notification

    async def create_notification(
        self,
        *,
        user_id: UUID | None,
        title: str,
        content: str,
        type: NotificationType = NotificationType.SYSTEM,
        action_url: str | None = None,
        is_read: bool = False,
    ) -> Notification:
        """Persist a new notification row within the active transaction."""
        notification = Notification(
            user_id=user_id,
            title=title[:255],
            content=content,
            type=type,
            is_read=is_read,
            action_url=action_url,
        )
        self.db.add(notification)
        await self.db.flush()
        return notification

    async def list_active_admin_ids(self) -> list[UUID]:
        """Return IDs of active, non-deleted admin users for system notifications."""
        stmt = select(User.id).where(
            User.role == UserRole.ADMIN,
            User.is_locked.is_(False),
            User.deleted_at.is_(None),
        )
        return list((await self.db.execute(stmt)).scalars().all())
