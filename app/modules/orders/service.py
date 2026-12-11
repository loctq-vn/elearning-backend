"""Orders business services (Contract 08 §8.1–8.4; Architecture 10 §5.6, §8.4)."""

from __future__ import annotations

import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.payos import (
    PayOSAdapter,
    PayOSGatewayError,
    PayOSWebhookVerificationError,
)
from app.core.config import settings
from app.core.errors import AppError
from app.db.models.schema import NotificationType, Order, OrderStatus, User
from app.modules.notifications.service import NotificationService
from app.modules.orders.repository import OrderRepository
from app.modules.orders.schemas import (
    OrderCancelResponse,
    OrderCreateResponse,
    OrderStatusResponse,
    PayOSWebhookAckResponse,
)

logger = logging.getLogger(__name__)


def _generate_payos_order_code() -> int:
    """Generate a positive 15-digit integer compatible with PayOS orderCode limits."""
    return int(time.time() * 1000) * 100 + secrets.randbelow(100)


class OrderService:
    """Service coordinating order creation, status polling, cancellation, and PayOS webhooks."""

    def __init__(
        self,
        db: AsyncSession,
        *,
        payos_adapter: PayOSAdapter | None = None,
    ) -> None:
        self.db = db
        self.repo = OrderRepository(db)
        self.payos = payos_adapter or PayOSAdapter(settings)

    async def _get_owned_order(self, order_id: UUID, current_user: User) -> Order:
        order = await self.repo.get_by_id(order_id)
        if order is None:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Đơn hàng không tồn tại.",
            )
        if order.user_id != current_user.id:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="Bạn không có quyền truy cập đơn hàng này.",
            )
        return order

    async def create_order(
        self,
        *,
        course_id: UUID,
        current_user: User,
    ) -> OrderCreateResponse:
        """Create a pending order and generate a PayOS payment link + VietQR (§8.1)."""
        course = await self.repo.get_published_course(course_id)
        if course is None:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message="Khóa học không tồn tại hoặc chưa được xuất bản.",
            )

        if course.price <= 0:
            raise AppError(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Khóa học miễn phí không cần thanh toán.",
            )

        existing_enrollment = await self.repo.get_enrollment(current_user.id, course.id)
        if existing_enrollment is not None:
            raise AppError(
                status_code=400,
                code="ALREADY_ENROLLED",
                message="Bạn đã sở hữu khóa học này.",
            )

        ttl_seconds = await self.repo.get_order_ttl_seconds(settings.order_ttl_seconds)
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=ttl_seconds)
        order_code_int = _generate_payos_order_code()
        order_code_str = str(order_code_int)

        # Commit pending order before calling PayOS so no DB transaction stays open across network I/O.
        order = await self.repo.create_order(
            order_code=order_code_str,
            user_id=current_user.id,
            course_id=course.id,
            amount=course.price,
            expires_at=expires_at,
        )
        await self.db.commit()

        try:
            payment_link = await self.payos.create_payment_link(
                order_code=order_code_int,
                amount=course.price,
                description=f"DH{order_code_int}",
                item_name=course.title,
                expired_at=int(expires_at.timestamp()),
                buyer_name=current_user.full_name,
                buyer_email=current_user.email,
            )
        except PayOSGatewayError as exc:
            order.status = OrderStatus.FAILED
            order.failure_reason = str(exc)[:500]
            order.updated_at = datetime.now(timezone.utc)
            await self.db.commit()
            raise AppError(
                status_code=502,
                code="PAYMENT_GATEWAY_ERROR",
                message="Không thể tạo mã thanh toán. Vui lòng thử lại.",
            ) from exc

        order.qr_code_url = payment_link.qr_code_url
        order.payment_url = payment_link.checkout_url
        order.payos_payment_id = payment_link.payment_link_id
        order.updated_at = datetime.now(timezone.utc)
        await self.db.commit()

        return OrderCreateResponse(
            order_id=order.id,
            order_code=order.order_code,
            amount=order.amount,
            course_title=course.title,
            qr_code_url=payment_link.qr_code_url,
            payment_url=payment_link.checkout_url,
            expires_at=order.expires_at,
            status=order.status.value,
        )

    async def get_order_status(
        self,
        *,
        order_id: UUID,
        current_user: User,
    ) -> OrderStatusResponse:
        """Return current payment status for polling, expiring stale pending orders (§8.2)."""
        order = await self._get_owned_order(order_id, current_user)
        now = datetime.now(timezone.utc)
        if order.status == OrderStatus.PENDING and order.expires_at <= now:
            updated = await self.repo.mark_expired_if_pending(order.id, now=now)
            if updated:
                await self.db.commit()
                await self.db.refresh(order)

        return OrderStatusResponse(
            order_id=order.id,
            status=order.status.value,
            paid_at=order.paid_at,
            transaction_id=order.transaction_id,
            failure_reason=order.failure_reason,
        )

    async def cancel_order(
        self,
        *,
        order_id: UUID,
        current_user: User,
    ) -> OrderCancelResponse:
        """Cancel a pending order locally and on PayOS (§8.3)."""
        order = await self._get_owned_order(order_id, current_user)
        if order.status == OrderStatus.PAID:
            raise AppError(
                status_code=400,
                code="ORDER_ALREADY_PAID",
                message="Đơn hàng đã được thanh toán.",
            )
        if order.status == OrderStatus.CANCELLED:
            raise AppError(
                status_code=400,
                code="ORDER_ALREADY_CANCELLED",
                message="Đơn hàng đã được hủy.",
            )
        if order.status != OrderStatus.PENDING:
            raise AppError(
                status_code=400,
                code="ORDER_CANNOT_BE_CANCELLED",
                message="Đơn hàng không ở trạng thái chờ thanh toán.",
            )

        now = datetime.now(timezone.utc)
        if order.expires_at <= now:
            if await self.repo.mark_expired_if_pending(order.id, now=now):
                await self.db.commit()
            raise AppError(
                status_code=400,
                code="ORDER_EXPIRED",
                message="Đơn hàng đã hết hạn thanh toán.",
            )

        try:
            payos_status = await self.payos.cancel_payment_link(
                int(order.order_code),
                cancellation_reason="Học viên hủy đơn hàng",
            )
            if payos_status.status.upper() == "PAID":
                raise AppError(
                    status_code=400,
                    code="ORDER_ALREADY_PAID",
                    message="Đơn hàng đã được thanh toán.",
                )
        except PayOSGatewayError as exc:
            logger.warning(
                "PayOS cancel_payment_link warning for order %s: %s",
                order.order_code,
                exc,
            )
            try:
                payos_status = await self.payos.get_payment_link(int(order.order_code))
                if payos_status.status.upper() == "PAID":
                    raise AppError(
                        status_code=400,
                        code="ORDER_ALREADY_PAID",
                        message="Đơn hàng đã được thanh toán.",
                    ) from exc
            except PayOSGatewayError:
                pass

        cancelled = await self.repo.mark_cancelled_if_pending(order.id, now=datetime.now(timezone.utc))
        if not cancelled:
            await self.db.rollback()
            refreshed = await self.repo.get_by_id(order.id)
            if refreshed and refreshed.status == OrderStatus.PAID:
                raise AppError(
                    status_code=400,
                    code="ORDER_ALREADY_PAID",
                    message="Đơn hàng đã được thanh toán.",
                )
            if refreshed and refreshed.status == OrderStatus.CANCELLED:
                raise AppError(
                    status_code=400,
                    code="ORDER_ALREADY_CANCELLED",
                    message="Đơn hàng đã được hủy.",
                )
            raise AppError(
                status_code=400,
                code="ORDER_CANNOT_BE_CANCELLED",
                message="Đơn hàng không thể hủy ở trạng thái hiện tại.",
            )

        await self.db.commit()
        return OrderCancelResponse(
            order_id=order.id,
            status=OrderStatus.CANCELLED.value,
            message="Đơn hàng đã được hủy.",
        )

    async def handle_payos_webhook(self, payload: dict[str, Any]) -> PayOSWebhookAckResponse:
        """Verify HMAC webhook from PayOS and atomically mark order paid + create enrollment (§8.4)."""
        try:
            verified = await self.payos.verify_webhook(payload)
        except PayOSWebhookVerificationError as exc:
            logger.warning("Rejected PayOS webhook with invalid signature/payload: %s", exc)
            raise AppError(
                status_code=400,
                code="INVALID_WEBHOOK_SIGNATURE",
                message="Chữ ký webhook không hợp lệ.",
            ) from exc
        except PayOSGatewayError as exc:
            raise AppError(
                status_code=502,
                code="PAYMENT_GATEWAY_ERROR",
                message="Không thể xác thực webhook PayOS.",
            ) from exc

        now = datetime.now(timezone.utc)
        order = await self.repo.get_by_order_code_for_update(str(verified.order_code))
        if order is None:
            # PayOS confirmWebhook sends a probe payload with sample orderCode (e.g. 123).
            logger.info("Ignoring PayOS webhook for unknown order_code=%s", verified.order_code)
            await self.db.rollback()
            return PayOSWebhookAckResponse(received=True)

        # Idempotent handling: repeated webhooks never duplicate mutations.
        if order.status == OrderStatus.PAID:
            await self.db.rollback()
            return PayOSWebhookAckResponse(received=True)

        if order.status != OrderStatus.PENDING:
            logger.info(
                "Ignoring PayOS webhook for order_code=%s in status=%s",
                order.order_code,
                order.status.value,
            )
            await self.db.rollback()
            return PayOSWebhookAckResponse(received=True)

        if verified.amount != order.amount:
            order.status = OrderStatus.FAILED
            order.failure_reason = f"Số tiền thanh toán không khớp ({verified.amount} != {order.amount})."
            order.updated_at = now
            await self.db.commit()
            return PayOSWebhookAckResponse(received=True)

        if order.expires_at < now:
            order.status = OrderStatus.EXPIRED
            order.failure_reason = "Giao dịch nhận được sau thời hạn thanh toán."
            order.updated_at = now
            await self.db.commit()
            return PayOSWebhookAckResponse(received=True)

        if verified.success and verified.code == "00":
            order.status = OrderStatus.PAID
            order.paid_at = now
            order.transaction_id = verified.reference or verified.payment_link_id
            order.failure_reason = None
            order.updated_at = now

            created = await self.repo.create_paid_enrollment_idempotent(
                order.user_id,
                order.course_id,
            )
            if created:
                course_title = await self.repo.get_course_title(order.course_id) or "khóa học"
                await NotificationService(self.db).notify_user(
                    user_id=order.user_id,
                    title="Thanh toán khóa học thành công",
                    body=f"Đơn hàng #{order.order_code} đã thanh toán thành công. Bạn đã mở khóa khóa học {course_title}.",
                    type=NotificationType.PAYMENT,
                    action_url=f"/courses/{order.course_id}",
                )
            await self.db.commit()
        else:
            order.status = OrderStatus.FAILED
            order.failure_reason = verified.desc or "Thanh toán thất bại."
            order.updated_at = now
            await self.db.commit()

        return PayOSWebhookAckResponse(received=True)
