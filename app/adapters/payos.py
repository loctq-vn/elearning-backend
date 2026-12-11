"""PayOS payment adapter boundary."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus

from payos import AsyncPayOS, PayOSError, WebhookError
from payos.types.v2.payment_requests import CreatePaymentLinkRequest, ItemData

from app.core.config import Settings, settings

logger = logging.getLogger(__name__)

DEFAULT_PAYOS_TIMEOUT_SECONDS = 15.0


class PayOSGatewayError(Exception):
    """Raised when PayOS credentials are missing or the gateway call fails."""


class PayOSWebhookVerificationError(Exception):
    """Raised when an incoming PayOS webhook payload or HMAC signature is invalid."""


@dataclass(frozen=True)
class PayOSPaymentLinkResult:
    """Normalized payment link result returned by PayOS."""

    order_code: int
    payment_link_id: str
    checkout_url: str
    qr_code: str
    qr_code_url: str
    bin: str | None
    account_number: str | None
    account_name: str | None
    amount: int
    description: str
    status: str
    expired_at: int | None


@dataclass(frozen=True)
class PayOSPaymentStatusResult:
    """Normalized payment link status returned by PayOS."""

    id: str
    order_code: int
    amount: int
    amount_paid: int
    amount_remaining: int
    status: str
    cancellation_reason: str | None = None
    canceled_at: str | None = None


@dataclass(frozen=True)
class PayOSWebhookResult:
    """Verified PayOS webhook payload normalized for order processing."""

    order_code: int
    amount: int
    description: str
    payment_link_id: str
    reference: str | None
    code: str
    desc: str
    success: bool
    transaction_date_time: str | None = None


def build_vietqr_image_url(
    *,
    bin_code: str | None,
    account_number: str | None,
    account_name: str | None,
    amount: int,
    description: str,
    raw_qr_code: str,
    checkout_url: str,
) -> str:
    """Build a VietQR image URL from PayOS bank metadata, falling back gracefully."""
    if raw_qr_code.startswith(("http://", "https://")):
        return raw_qr_code
    if bin_code and account_number:
        url = (
            f"https://img.vietqr.io/image/{bin_code}-{account_number}-compact2.svg"
            f"?amount={amount}&addInfo={quote_plus(description)}"
        )
        if account_name:
            url += f"&accountName={quote_plus(account_name)}"
        return url
    return raw_qr_code or checkout_url


class PayOSAdapter:
    """Async adapter wrapping the official PayOS Python SDK."""

    def __init__(
        self,
        app_settings: Settings | None = None,
        *,
        timeout: float = DEFAULT_PAYOS_TIMEOUT_SECONDS,
    ) -> None:
        self._settings = app_settings or settings
        self._timeout = timeout

    def _ensure_credentials(self) -> tuple[str, str, str]:
        client_id = self._settings.payos_client_id.strip()
        api_key = self._settings.payos_api_key.strip()
        checksum_key = self._settings.payos_checksum_key.strip()
        if not client_id or not api_key or not checksum_key:
            raise PayOSGatewayError("Thiếu cấu hình PayOS (CLIENT_ID, API_KEY hoặc CHECKSUM_KEY).")
        return client_id, api_key, checksum_key

    def _build_client(self) -> AsyncPayOS:
        client_id, api_key, checksum_key = self._ensure_credentials()
        return AsyncPayOS(
            client_id=client_id,
            api_key=api_key,
            checksum_key=checksum_key,
            timeout=self._timeout,
            max_retries=1,
        )

    async def create_payment_link(
        self,
        *,
        order_code: int,
        amount: int,
        description: str,
        item_name: str,
        return_url: str | None = None,
        cancel_url: str | None = None,
        expired_at: int | None = None,
        buyer_name: str | None = None,
        buyer_email: str | None = None,
    ) -> PayOSPaymentLinkResult:
        """Create a PayOS payment link and VietQR payload outside any DB transaction."""
        resolved_return_url = (return_url or self._settings.payos_return_url).strip()
        resolved_cancel_url = (cancel_url or self._settings.payos_cancel_url).strip()
        if not resolved_return_url or not resolved_cancel_url:
            raise PayOSGatewayError("Thiếu PAYOS_RETURN_URL hoặc PAYOS_CANCEL_URL.")

        request = CreatePaymentLinkRequest(
            order_code=order_code,
            amount=amount,
            description=description,
            return_url=resolved_return_url,
            cancel_url=resolved_cancel_url,
            expired_at=expired_at,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            items=[ItemData(name=item_name[:100], quantity=1, price=amount)],
        )

        try:
            async with self._build_client() as client:
                res = await client.payment_requests.create(request)
        except PayOSError as exc:
            logger.warning("PayOS create_payment_link failed: %s", exc)
            raise PayOSGatewayError(f"PayOS tạo link thanh toán thất bại: {exc}") from exc
        except Exception as exc:
            logger.exception("Unexpected error calling PayOS create_payment_link")
            raise PayOSGatewayError(f"Không thể kết nối cổng thanh toán PayOS: {exc}") from exc

        qr_code_url = build_vietqr_image_url(
            bin_code=res.bin,
            account_number=res.account_number,
            account_name=res.account_name,
            amount=res.amount,
            description=res.description,
            raw_qr_code=res.qr_code,
            checkout_url=res.checkout_url,
        )
        return PayOSPaymentLinkResult(
            order_code=res.order_code,
            payment_link_id=res.payment_link_id,
            checkout_url=res.checkout_url,
            qr_code=res.qr_code,
            qr_code_url=qr_code_url,
            bin=res.bin,
            account_number=res.account_number,
            account_name=res.account_name,
            amount=res.amount,
            description=res.description,
            status=res.status,
            expired_at=res.expired_at,
        )

    async def get_payment_link(self, order_code_or_id: int | str) -> PayOSPaymentStatusResult:
        """Fetch current payment status from PayOS."""
        try:
            async with self._build_client() as client:
                res = await client.payment_requests.get(order_code_or_id)
        except PayOSError as exc:
            logger.warning("PayOS get_payment_link failed: %s", exc)
            raise PayOSGatewayError(f"Không thể kiểm tra trạng thái PayOS: {exc}") from exc
        except Exception as exc:
            logger.exception("Unexpected error calling PayOS get_payment_link")
            raise PayOSGatewayError(f"Lỗi kết nối PayOS: {exc}") from exc

        return PayOSPaymentStatusResult(
            id=res.id,
            order_code=res.order_code,
            amount=res.amount,
            amount_paid=res.amount_paid,
            amount_remaining=res.amount_remaining,
            status=res.status,
            cancellation_reason=res.cancellation_reason,
            canceled_at=res.canceled_at,
        )

    async def cancel_payment_link(
        self,
        order_code_or_id: int | str,
        *,
        cancellation_reason: str | None = None,
    ) -> PayOSPaymentStatusResult:
        """Cancel an existing PayOS payment link."""
        try:
            async with self._build_client() as client:
                res = await client.payment_requests.cancel(
                    order_code_or_id,
                    cancellation_reason=cancellation_reason,
                )
        except PayOSError as exc:
            logger.warning("PayOS cancel_payment_link failed: %s", exc)
            raise PayOSGatewayError(f"PayOS hủy link thanh toán thất bại: {exc}") from exc
        except Exception as exc:
            logger.exception("Unexpected error calling PayOS cancel_payment_link")
            raise PayOSGatewayError(f"Lỗi kết nối PayOS khi hủy đơn: {exc}") from exc

        return PayOSPaymentStatusResult(
            id=res.id,
            order_code=res.order_code,
            amount=res.amount,
            amount_paid=res.amount_paid,
            amount_remaining=res.amount_remaining,
            status=res.status,
            cancellation_reason=res.cancellation_reason,
            canceled_at=res.canceled_at,
        )

    async def verify_webhook(self, payload: dict[str, Any] | bytes | str) -> PayOSWebhookResult:
        """Verify HMAC-SHA256 signature on an incoming PayOS webhook payload."""
        try:
            async with self._build_client() as client:
                data = await client.webhooks.verify(payload)
        except WebhookError as exc:
            raise PayOSWebhookVerificationError(str(exc)) from exc
        except PayOSGatewayError:
            raise
        except Exception as exc:
            raise PayOSWebhookVerificationError(f"Payload webhook không hợp lệ: {exc}") from exc

        top_code = payload.get("code") if isinstance(payload, dict) else None
        top_desc = payload.get("desc") if isinstance(payload, dict) else None
        top_success = payload.get("success") if isinstance(payload, dict) else None

        code = str(data.code or top_code or "")
        desc = str(data.desc or top_desc or "")
        success = bool(top_success) if top_success is not None else (code == "00")

        return PayOSWebhookResult(
            order_code=data.order_code,
            amount=data.amount,
            description=data.description,
            payment_link_id=data.payment_link_id,
            reference=data.reference or None,
            code=code,
            desc=desc,
            success=success,
            transaction_date_time=data.transaction_date_time,
        )

    async def confirm_webhook(self, webhook_url: str) -> str:
        """Register and validate the HTTPS webhook URL with PayOS."""
        try:
            async with self._build_client() as client:
                res = await client.webhooks.confirm(webhook_url)
        except (WebhookError, PayOSError) as exc:
            raise PayOSGatewayError(f"Xác nhận webhook PayOS thất bại: {exc}") from exc
        except Exception as exc:
            raise PayOSGatewayError(f"Lỗi kết nối PayOS khi xác nhận webhook: {exc}") from exc
        return res.webhook_url
