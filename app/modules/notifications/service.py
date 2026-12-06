"""Notifications business logic layer (Contract 08 §10; Doc 09 notifications)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.schemas import PaginatedResponse, build_paginated_response
from app.db.models.schema import Notification, NotificationType, User
from app.modules.notifications.repository import NotificationRepository
from app.modules.notifications.schemas import (
    NotificationItemOut,
    NotificationReadOut,
    UnreadCountOut,
)


class NotificationService:
    """Service handling notification delivery, read-state updates, and event creation."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = NotificationRepository(db)

    async def get_unread_count(self, current_user: User) -> UnreadCountOut:
        """Return count of unread notifications for the current user (§10.1)."""
        count = await self.repo.count_unread(current_user.id)
        return UnreadCountOut(count=count)

    async def list_notifications(
        self,
        current_user: User,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedResponse[NotificationItemOut]:
        """Return paginated notifications for the current user (§10.2)."""
        items, total = await self.repo.list_for_user(
            current_user.id,
            page=page,
            page_size=page_size,
        )
        serialized = [NotificationItemOut.model_validate(item) for item in items]
        return build_paginated_response(
            serialized,
            total=total,
            page=page,
            page_size=page_size,
        )

    async def mark_as_read(
        self,
        notification_id: UUID,
        current_user: User,
    ) -> NotificationReadOut:
        """Mark a visible notification as read; reject notifications owned by others (§10.3)."""
        notification = await self.repo.get_by_id(notification_id)
        if notification is None:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Thông báo không tồn tại.",
            )

        if notification.user_id is not None and notification.user_id != current_user.id:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="Bạn không có quyền thao tác trên thông báo này.",
            )

        if not notification.is_read:
            await self.repo.mark_as_read(notification)
            await self.db.commit()

        return NotificationReadOut(message="OK")

    async def notify_user(
        self,
        *,
        user_id: UUID,
        title: str,
        body: str,
        type: NotificationType = NotificationType.SYSTEM,
        action_url: str | None = None,
    ) -> Notification:
        """Create an in-app notification for a specific user (flushes within caller tx)."""
        return await self.repo.create_notification(
            user_id=user_id,
            title=title,
            content=body,
            type=type,
            action_url=action_url,
        )

    async def notify_broadcast(
        self,
        *,
        title: str,
        body: str,
        type: NotificationType = NotificationType.SYSTEM,
        action_url: str | None = None,
    ) -> Notification:
        """Create a broadcast in-app notification visible to all users (user_id IS NULL)."""
        return await self.repo.create_notification(
            user_id=None,
            title=title,
            content=body,
            type=type,
            action_url=action_url,
        )

    async def notify_admins(
        self,
        *,
        title: str,
        body: str,
        type: NotificationType = NotificationType.SYSTEM,
        action_url: str | None = None,
    ) -> list[Notification]:
        """Create targeted in-app notifications for all active admin users."""
        admin_ids = await self.repo.list_active_admin_ids()
        created: list[Notification] = []
        for admin_id in admin_ids:
            created.append(
                await self.repo.create_notification(
                    user_id=admin_id,
                    title=title,
                    content=body,
                    type=type,
                    action_url=action_url,
                )
            )
        return created
