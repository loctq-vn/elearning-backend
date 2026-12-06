"""Notifications request and response schemas (Contract 08 §10)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.db.models.schema import NotificationType


class UnreadCountOut(BaseModel):
    """Unread notifications badge count response (§10.1)."""

    count: int = Field(..., ge=0, description="Số thông báo chưa đọc")


class NotificationItemOut(BaseModel):
    """Notification item response schema (§10.2)."""

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    id: UUID
    title: str
    body: str = Field(..., validation_alias="content", description="Nội dung thông báo")
    type: NotificationType
    is_read: bool
    action_url: str | None = None
    created_at: datetime


class NotificationReadOut(BaseModel):
    """Mark-notification-as-read response schema (§10.3)."""

    message: str = "OK"
