"""Notifications endpoints — Contract 08 §10."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import AppError
from app.core.permissions import require_authenticated
from app.core.schemas import ErrorResponse, PaginatedResponse
from app.db.models.schema import User
from app.db.session import get_db_session
from app.modules.notifications.schemas import (
    NotificationItemOut,
    NotificationReadOut,
    UnreadCountOut,
)
from app.modules.notifications.service import NotificationService

router = APIRouter(prefix="/notifications", tags=["notifications"])

_AUTH_ERRORS: dict[int | str, dict[str, object]] = {
    401: {
        "model": ErrorResponse,
        "description": "Chưa xác thực (`UNAUTHORIZED` / `TOKEN_EXPIRED`)",
    },
    403: {
        "model": ErrorResponse,
        "description": "Tài khoản bị khóa hoặc không có quyền (`FORBIDDEN`)",
    },
}


async def _apply_debug_notification_error(
    debug_error: str | None = Header(
        default=None,
        alias="X-Debug-Notification-Error",
        include_in_schema=False,
    ),
) -> None:
    """Allow controlled 401/403/429/500 simulation on staging via header outside production."""
    if not debug_error or settings.app_env.strip().lower() == "production":
        return

    token = debug_error.strip().lower()
    if token in {"401", "unauthorized"}:
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Phiên đăng nhập không hợp lệ (staging debug).",
        )
    if token in {"403", "forbidden"}:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="Bạn không có quyền truy cập thông báo này (staging debug).",
        )
    if token in {"429", "rate_limited"}:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message="Bạn gửi yêu cầu quá nhanh. Vui lòng thử lại sau 30 giây.",
            details={"retry_after_seconds": 30},
            headers={"Retry-After": "30"},
        )
    if token in {"500", "internal_error"}:
        raise AppError(
            status_code=500,
            code="INTERNAL_ERROR",
            message="Đã xảy ra lỗi hệ thống (staging debug).",
        )


@router.get(
    "/unread-count",
    response_model=UnreadCountOut,
    status_code=status.HTTP_200_OK,
    summary="Lấy số thông báo chưa đọc (§10.1)",
    responses=_AUTH_ERRORS,
)
async def get_unread_count(
    _: None = Depends(_apply_debug_notification_error),
    current_user: User = Depends(require_authenticated),
    db: AsyncSession = Depends(get_db_session),
) -> UnreadCountOut:
    """Trả số lượng thông báo chưa đọc của người dùng hiện tại (gồm thông báo quảng bá)."""
    return await NotificationService(db).get_unread_count(current_user)


@router.get(
    "",
    response_model=PaginatedResponse[NotificationItemOut],
    status_code=status.HTTP_200_OK,
    summary="Lấy danh sách thông báo phân trang (§10.2)",
    responses={
        400: {
            "model": ErrorResponse,
            "description": "Tham số phân trang không hợp lệ (`VALIDATION_ERROR`)",
        },
        **_AUTH_ERRORS,
    },
)
async def list_notifications(
    page: int = Query(1, ge=1, description="Trang hiện tại"),
    page_size: int = Query(20, ge=1, le=100, description="Số thông báo mỗi trang"),
    _: None = Depends(_apply_debug_notification_error),
    current_user: User = Depends(require_authenticated),
    db: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[NotificationItemOut]:
    """Lấy danh sách thông báo của người dùng kèm thông báo quảng bá, mới nhất trước."""
    return await NotificationService(db).list_notifications(
        current_user,
        page=page,
        page_size=page_size,
    )


@router.put(
    "/{notification_id}/read",
    response_model=NotificationReadOut,
    status_code=status.HTTP_200_OK,
    summary="Đánh dấu thông báo đã đọc (§10.3)",
    responses={
        **_AUTH_ERRORS,
        404: {
            "model": ErrorResponse,
            "description": "Thông báo không tồn tại (`NOT_FOUND`)",
        },
    },
)
async def mark_notification_read(
    notification_id: UUID,
    _: None = Depends(_apply_debug_notification_error),
    current_user: User = Depends(require_authenticated),
    db: AsyncSession = Depends(get_db_session),
) -> NotificationReadOut:
    """Đánh dấu một thông báo thuộc về người dùng hoặc quảng bá là đã đọc."""
    return await NotificationService(db).mark_as_read(notification_id, current_user)
