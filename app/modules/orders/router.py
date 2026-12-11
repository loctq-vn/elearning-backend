"""Orders and PayOS webhook endpoints (Contract 08 §8.1–8.4)."""

from __future__ import annotations

import html
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.permissions import require_student
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.schemas import ErrorResponse
from app.db.models.schema import User
from app.db.session import get_db_session
from app.modules.orders.schemas import (
    OrderCancelResponse,
    OrderCreateRequest,
    OrderCreateResponse,
    OrderStatusResponse,
    PayOSWebhookAckResponse,
)
from app.modules.orders.service import OrderService

router = APIRouter(prefix="/orders", tags=["orders"])
webhook_router = APIRouter(prefix="/webhooks", tags=["webhooks"])

_webhook_rate_limiter = SlidingWindowRateLimiter()
_WEBHOOK_RATE_LIMIT_PER_MINUTE = 120

_AUTH_ERRORS: dict[int | str, dict[str, object]] = {
    401: {
        "model": ErrorResponse,
        "description": "Chưa xác thực (`UNAUTHORIZED` / `TOKEN_EXPIRED`)",
    },
    403: {
        "model": ErrorResponse,
        "description": "Không có quyền truy cập (`FORBIDDEN`)",
    },
}


def _render_payment_html(*, title: str, heading: str, message: str, order_code: str | None, accent: str) -> str:
    safe_order = html.escape(order_code) if order_code else "—"
    safe_title = html.escape(title)
    safe_heading = html.escape(heading)
    safe_message = html.escape(message)
    return f"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #f6f8fb;
      color: #1f2937;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      margin: 0;
      padding: 16px;
    }}
    .card {{
      background: #ffffff;
      border-radius: 14px;
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.08);
      max-width: 420px;
      width: 100%;
      padding: 28px 24px;
      text-align: center;
      border-top: 5px solid {accent};
    }}
    h1 {{ font-size: 20px; margin: 0 0 10px; }}
    p {{ font-size: 14px; line-height: 1.5; color: #4b5563; margin: 8px 0; }}
    .code {{
      display: inline-block;
      margin-top: 10px;
      padding: 6px 12px;
      border-radius: 8px;
      background: #f3f4f6;
      font-family: monospace;
      font-size: 13px;
      color: #111827;
    }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{safe_heading}</h1>
    <p>{safe_message}</p>
    <div class="code">Mã đơn hàng: {safe_order}</div>
    <p style="margin-top: 16px; font-size: 13px; color: #6b7280;">
      Bạn có thể đóng trang này và quay lại ứng dụng.
    </p>
  </div>
</body>
</html>"""


@router.get(
    "/payos-return",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def payos_return_page(
    orderCode: str | None = Query(default=None),
) -> HTMLResponse:
    """Lightweight HTML landing page when PayOS redirects after payment."""
    body = _render_payment_html(
        title="Kết quả thanh toán PayOS",
        heading="Đã ghi nhận thanh toán",
        message="Giao dịch đang được hệ thống xác nhận tự động. Khóa học sẽ được mở khóa ngay khi hoàn tất.",
        order_code=orderCode,
        accent="#16a34a",
    )
    return HTMLResponse(content=body, status_code=status.HTTP_200_OK)


@router.get(
    "/payos-cancel",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def payos_cancel_page(
    orderCode: str | None = Query(default=None),
) -> HTMLResponse:
    """Lightweight HTML landing page when the user cancels on PayOS checkout."""
    body = _render_payment_html(
        title="Hủy thanh toán PayOS",
        heading="Thanh toán đã bị hủy",
        message="Bạn đã hủy thao tác thanh toán trên PayOS. Không có khoản tiền nào được trừ.",
        order_code=orderCode,
        accent="#dc2626",
    )
    return HTMLResponse(content=body, status_code=status.HTTP_200_OK)


@router.post(
    "",
    response_model=OrderCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Tạo đơn hàng thanh toán + QR VietQR (§8.1)",
    responses={
        **_AUTH_ERRORS,
        400: {"model": ErrorResponse, "description": "Đã mua khóa học hoặc dữ liệu không hợp lệ (`ALREADY_ENROLLED` / `VALIDATION_ERROR`)"},
        404: {"model": ErrorResponse, "description": "Khóa học không tồn tại (`NOT_FOUND`)"},
        502: {"model": ErrorResponse, "description": "Lỗi cổng thanh toán PayOS (`PAYMENT_GATEWAY_ERROR`)"},
    },
)
async def create_order(
    payload: OrderCreateRequest,
    current_user: User = Depends(require_student),
    db: AsyncSession = Depends(get_db_session),
) -> OrderCreateResponse:
    """Khởi tạo đơn hàng cho khóa học trả phí và trả về thông tin QR/link thanh toán PayOS."""
    return await OrderService(db).create_order(
        course_id=payload.course_id,
        current_user=current_user,
    )


@router.get(
    "/{order_id}/status",
    response_model=OrderStatusResponse,
    status_code=status.HTTP_200_OK,
    summary="Kiểm tra trạng thái thanh toán (Polling §8.2)",
    responses={
        **_AUTH_ERRORS,
        404: {"model": ErrorResponse, "description": "Đơn hàng không tồn tại (`NOT_FOUND`)"},
    },
)
async def get_order_status(
    order_id: UUID,
    current_user: User = Depends(require_student),
    db: AsyncSession = Depends(get_db_session),
) -> OrderStatusResponse:
    """Trả trạng thái đơn hàng hiện tại để FE polling mỗi 3 giây."""
    return await OrderService(db).get_order_status(
        order_id=order_id,
        current_user=current_user,
    )


@router.put(
    "/{order_id}/cancel",
    response_model=OrderCancelResponse,
    status_code=status.HTTP_200_OK,
    summary="Hủy đơn hàng đang chờ thanh toán (§8.3)",
    responses={
        **_AUTH_ERRORS,
        400: {"model": ErrorResponse, "description": "Đơn đã thanh toán hoặc đã hủy (`ORDER_ALREADY_PAID` / `ORDER_ALREADY_CANCELLED`)"},
        404: {"model": ErrorResponse, "description": "Đơn hàng không tồn tại (`NOT_FOUND`)"},
    },
)
async def cancel_order(
    order_id: UUID,
    current_user: User = Depends(require_student),
    db: AsyncSession = Depends(get_db_session),
) -> OrderCancelResponse:
    """Hủy đơn hàng ở trạng thái pending và đồng bộ hủy payment link trên PayOS."""
    return await OrderService(db).cancel_order(
        order_id=order_id,
        current_user=current_user,
    )


@webhook_router.post(
    "/payos",
    response_model=PayOSWebhookAckResponse,
    status_code=status.HTTP_200_OK,
    summary="Webhook xác nhận thanh toán từ PayOS (§8.4)",
    responses={
        400: {"model": ErrorResponse, "description": "Payload hoặc chữ ký HMAC không hợp lệ (`INVALID_WEBHOOK_SIGNATURE` / `VALIDATION_ERROR`)"},
        429: {"model": ErrorResponse, "description": "Vượt quá giới hạn tần suất (`RATE_LIMITED`)"},
    },
)
async def payos_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db_session),
) -> PayOSWebhookAckResponse:
    """Nhận thông báo giao dịch server-to-server từ PayOS, kiểm tra HMAC và cấp quyền học nguyên tử."""
    forwarded_for = request.headers.get("x-forwarded-for", "").strip()
    if forwarded_for:
        client_ip = forwarded_for.split(",")[0].strip() or "unknown"
    else:
        client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = _webhook_rate_limiter.check_and_record(
        f"payos_webhook:{client_ip}",
        limit=_WEBHOOK_RATE_LIMIT_PER_MINUTE,
        window_seconds=60,
    )
    if not allowed:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message=f"Quá nhiều yêu cầu webhook. Thử lại sau {retry_after} giây.",
            headers={"Retry-After": str(retry_after)},
        )

    try:
        raw_payload: Any = await request.json()
    except Exception as exc:
        raise AppError(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Payload JSON không hợp lệ.",
        ) from exc

    if not isinstance(raw_payload, dict):
        raise AppError(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Payload webhook phải là JSON object.",
        )

    return await OrderService(db).handle_payos_webhook(raw_payload)
