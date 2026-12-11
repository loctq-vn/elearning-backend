"""Orders request and response schemas (Contract 08 §8.1–8.4)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class OrderCreateRequest(BaseModel):
    """Payload to create a payment order for a paid course (§8.1)."""

    course_id: UUID


class OrderCreateResponse(BaseModel):
    """Payment order & VietQR details returned to the client (§8.1)."""

    model_config = ConfigDict(from_attributes=True)

    order_id: UUID
    order_code: str
    amount: int = Field(gt=0)
    course_title: str
    qr_code_url: str
    payment_url: str | None = None
    expires_at: datetime
    status: str


class OrderStatusResponse(BaseModel):
    """Polling payload for payment status (§8.2)."""

    model_config = ConfigDict(from_attributes=True)

    order_id: UUID
    status: str
    paid_at: datetime | None = None
    transaction_id: str | None = None
    failure_reason: str | None = None


class OrderCancelResponse(BaseModel):
    """Response payload after cancelling a pending order (§8.3)."""

    order_id: UUID
    status: str
    message: str


class PayOSWebhookAckResponse(BaseModel):
    """Standard acknowledgement returned to PayOS webhook (§8.4)."""

    received: bool = True
