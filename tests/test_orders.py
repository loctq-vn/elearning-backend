"""Tests for PayOS payment orders, polling, cancellation, webhook HMAC, and expiry (G1.01–G1.05)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from payos._crypto import CryptoProvider
from payos.types.webhooks import WebhookData
from sqlalchemy import delete, func, select

from app.adapters.payos import (
    PayOSAdapter,
    PayOSGatewayError,
    PayOSPaymentLinkResult,
    PayOSPaymentStatusResult,
)
from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import (
    Category,
    Course,
    CourseStatus,
    Enrollment,
    Instructor,
    Notification,
    NotificationType,
    Order,
    OrderStatus,
    User,
    UserRole,
)
from app.db.session import async_session_factory
from app.main import app
from app.modules.orders.repository import OrderRepository
from app.workers.order_expiry import expire_pending_orders

TEST_CHECKSUM_KEY = "test-checksum-key-0123456789abcdef0123456789abcdef0123456789abcdef"


def _sign_payos_webhook(data: dict[str, object], checksum_key: str = TEST_CHECKSUM_KEY) -> str:
    crypto = CryptoProvider()
    normalized = WebhookData(**data).model_dump_camel_case()  # type: ignore[arg-type]
    sig = crypto.create_signature_from_object(dict(normalized), checksum_key)
    assert sig is not None
    return sig


async def _create_user(*, role: UserRole = UserRole.STUDENT) -> tuple[User, str]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        user = User(
            id=uuid4(),
            full_name=f"Order User {suffix}",
            email=f"order_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=role,
            is_verified=True,
            is_locked=False,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user, create_access_token(user.id)


async def _create_course(*, price: int = 299000, status: CourseStatus = CourseStatus.PUBLISHED) -> tuple[Category, Instructor, Course]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        category = Category(id=uuid4(), name=f"Cat {suffix}", slug=f"cat-{suffix}")
        instructor = Instructor(
            id=uuid4(),
            name=f"Inst {suffix}",
            title="Giảng viên",
            bio="Bio",
        )
        session.add_all([category, instructor])
        await session.flush()
        course = Course(
            id=uuid4(),
            title=f"Course {suffix}",
            description="Test course",
            price=price,
            category_id=category.id,
            instructor_id=instructor.id,
            status=status,
        )
        session.add(course)
        await session.commit()
        await session.refresh(course)
        return category, instructor, course


async def _cleanup(
    *,
    user_ids: list[UUID] | None = None,
    course_ids: list[UUID] | None = None,
    category_ids: list[UUID] | None = None,
    instructor_ids: list[UUID] | None = None,
) -> None:
    async with async_session_factory() as session:
        if user_ids:
            await session.execute(delete(Notification).where(Notification.user_id.in_(user_ids)))
            await session.execute(delete(Order).where(Order.user_id.in_(user_ids)))
            await session.execute(delete(Enrollment).where(Enrollment.user_id.in_(user_ids)))
        if course_ids:
            await session.execute(delete(Order).where(Order.course_id.in_(course_ids)))
            await session.execute(delete(Enrollment).where(Enrollment.course_id.in_(course_ids)))
            await session.execute(delete(Course).where(Course.id.in_(course_ids)))
        if category_ids:
            await session.execute(delete(Category).where(Category.id.in_(category_ids)))
        if instructor_ids:
            await session.execute(delete(Instructor).where(Instructor.id.in_(instructor_ids)))
        if user_ids:
            await session.execute(delete(User).where(User.id.in_(user_ids)))
        await session.commit()


@pytest.mark.asyncio
async def test_html_return_and_cancel_pages_escape_order_code() -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ret_resp = await client.get("/api/orders/payos-return", params={"orderCode": "12345<script>"})
        assert ret_resp.status_code == 200
        assert "text/html" in ret_resp.headers["content-type"]
        assert "12345&lt;script&gt;" in ret_resp.text
        assert "<script>" not in ret_resp.text

        cancel_resp = await client.get("/api/orders/payos-cancel", params={"orderCode": "998877"})
        assert cancel_resp.status_code == 200
        assert "998877" in cancel_resp.text


@pytest.mark.asyncio
async def test_create_order_success_and_gateway_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    student, token = await _create_user()
    admin, admin_token = await _create_user(role=UserRole.ADMIN)
    category, instructor, paid_course = await _create_course(price=299000)
    _, _, free_course = await _create_course(price=0)

    async def fake_create_link(self: PayOSAdapter, **kwargs: object) -> PayOSPaymentLinkResult:
        order_code = int(kwargs["order_code"])  # type: ignore[arg-type]
        amount = int(kwargs["amount"])  # type: ignore[arg-type]
        description = str(kwargs["description"])
        return PayOSPaymentLinkResult(
            order_code=order_code,
            payment_link_id=f"plink_{order_code}",
            checkout_url=f"https://pay.payos.vn/web/{order_code}",
            qr_code="000201010212",
            qr_code_url=f"https://img.vietqr.io/image/970422-123456-compact2.png?amount={amount}&addInfo={description}",
            bin="970422",
            account_number="123456",
            account_name="TEST",
            amount=amount,
            description=description,
            status="PENDING",
            expired_at=kwargs.get("expired_at"),  # type: ignore[arg-type]
        )

    monkeypatch.setattr(PayOSAdapter, "create_payment_link", fake_create_link)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Admin cannot create student order
            admin_resp = await client.post(
                "/api/orders",
                json={"course_id": str(paid_course.id)},
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            assert admin_resp.status_code == 403

            # Free course cannot create paid order
            free_resp = await client.post(
                "/api/orders",
                json={"course_id": str(free_course.id)},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert free_resp.status_code == 400

            # Unknown course -> 404
            missing_resp = await client.post(
                "/api/orders",
                json={"course_id": str(uuid4())},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert missing_resp.status_code == 404

            # Happy path -> 201
            resp = await client.post(
                "/api/orders",
                json={"course_id": str(paid_course.id)},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 201
            body = resp.json()
            assert body["amount"] == 299000
            assert body["course_title"] == paid_course.title
            assert body["status"] == "pending"
            assert body["qr_code_url"].startswith("https://img.vietqr.io/image/")
            assert body["payment_url"].startswith("https://pay.payos.vn/web/")
            assert body["order_code"].isdigit()

            # Gateway error -> 502 PAYMENT_GATEWAY_ERROR and failed order recorded
            async def failing_create_link(self: PayOSAdapter, **kwargs: object) -> PayOSPaymentLinkResult:
                raise PayOSGatewayError("PayOS timeout")

            monkeypatch.setattr(PayOSAdapter, "create_payment_link", failing_create_link)
            err_resp = await client.post(
                "/api/orders",
                json={"course_id": str(paid_course.id)},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert err_resp.status_code == 502
            assert err_resp.json()["error"]["code"] == "PAYMENT_GATEWAY_ERROR"

        async with async_session_factory() as session:
            failed_orders = (
                await session.execute(
                    select(Order).where(
                        Order.user_id == student.id,
                        Order.status == OrderStatus.FAILED,
                    )
                )
            ).scalars().all()
            assert len(failed_orders) == 1
    finally:
        await _cleanup(
            user_ids=[student.id, admin.id],
            course_ids=[paid_course.id, free_course.id],
            category_ids=[category.id, free_course.category_id],
            instructor_ids=[instructor.id, free_course.instructor_id],
        )


@pytest.mark.asyncio
async def test_webhook_hmac_atomic_enrollment_and_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    student, token = await _create_user()
    category, instructor, paid_course = await _create_course(price=199000)

    monkeypatch.setattr(settings, "payos_client_id", "test-client-id")
    monkeypatch.setattr(settings, "payos_api_key", "test-api-key")
    monkeypatch.setattr(settings, "payos_checksum_key", TEST_CHECKSUM_KEY)

    async def fake_create_link(self: PayOSAdapter, **kwargs: object) -> PayOSPaymentLinkResult:
        order_code = int(kwargs["order_code"])  # type: ignore[arg-type]
        return PayOSPaymentLinkResult(
            order_code=order_code,
            payment_link_id=f"plink_{order_code}",
            checkout_url=f"https://pay.payos.vn/web/{order_code}",
            qr_code="000201",
            qr_code_url=f"https://img.vietqr.io/image/970422-123-compact2.png?amount={kwargs['amount']}",
            bin="970422",
            account_number="123",
            account_name="TEST",
            amount=int(kwargs["amount"]),  # type: ignore[arg-type]
            description=str(kwargs["description"]),
            status="PENDING",
            expired_at=kwargs.get("expired_at"),  # type: ignore[arg-type]
        )

    monkeypatch.setattr(PayOSAdapter, "create_payment_link", fake_create_link)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            create_resp = await client.post(
                "/api/orders",
                json={"course_id": str(paid_course.id)},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert create_resp.status_code == 201
            order_data = create_resp.json()
            order_id = UUID(order_data["order_id"])
            order_code_int = int(order_data["order_code"])

            webhook_data: dict[str, object] = {
                "orderCode": order_code_int,
                "amount": 199000,
                "description": f"DH{order_code_int}",
                "accountNumber": "123456789",
                "reference": "FT2634500001",
                "transactionDateTime": "2026-12-12 00:10:00",
                "currency": "VND",
                "paymentLinkId": f"plink_{order_code_int}",
                "code": "00",
                "desc": "success",
                "counterAccountBankId": "",
                "counterAccountBankName": "",
                "counterAccountName": "",
                "counterAccountNumber": "",
                "virtualAccountName": "",
                "virtualAccountNumber": "",
            }
            valid_sig = _sign_payos_webhook(webhook_data)

            # 1. Invalid signature must be rejected without mutating DB
            bad_resp = await client.post(
                "/api/webhooks/payos",
                json={
                    "code": "00",
                    "desc": "success",
                    "success": True,
                    "data": webhook_data,
                    "signature": "0" * 64,
                },
            )
            assert bad_resp.status_code == 400
            assert bad_resp.json()["error"]["code"] == "INVALID_WEBHOOK_SIGNATURE"

            status_before = await client.get(
                f"/api/orders/{order_id}/status",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert status_before.status_code == 200
            assert status_before.json()["status"] == "pending"

            # 2. Valid webhook -> order paid + 1 enrollment + 1 notification
            ok_payload = {
                "code": "00",
                "desc": "success",
                "success": True,
                "data": webhook_data,
                "signature": valid_sig,
            }
            ok_resp = await client.post("/api/webhooks/payos", json=ok_payload)
            assert ok_resp.status_code == 200
            assert ok_resp.json() == {"received": True}

            # 3. Duplicate webhook -> 200 idempotent, still only 1 enrollment
            dup_resp = await client.post("/api/webhooks/payos", json=ok_payload)
            assert dup_resp.status_code == 200
            assert dup_resp.json() == {"received": True}

            # 4. Unknown/probe orderCode (confirmWebhook) -> 200 received=True
            probe_data = {**webhook_data, "orderCode": 123, "amount": 3000, "description": "VQRIO123"}
            probe_resp = await client.post(
                "/api/webhooks/payos",
                json={
                    "code": "00",
                    "desc": "success",
                    "success": True,
                    "data": probe_data,
                    "signature": _sign_payos_webhook(probe_data),
                },
            )
            assert probe_resp.status_code == 200
            assert probe_resp.json() == {"received": True}

            # 5. Polling now reflects paid + transaction_id
            status_after = await client.get(
                f"/api/orders/{order_id}/status",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert status_after.status_code == 200
            assert status_after.json()["status"] == "paid"
            assert status_after.json()["transaction_id"] == "FT2634500001"
            assert status_after.json()["paid_at"] is not None

            # 6. Cannot cancel paid order
            cancel_paid = await client.put(
                f"/api/orders/{order_id}/cancel",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert cancel_paid.status_code == 400
            assert cancel_paid.json()["error"]["code"] == "ORDER_ALREADY_PAID"

            # 7. Cannot buy same course again
            rebuy_resp = await client.post(
                "/api/orders",
                json={"course_id": str(paid_course.id)},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert rebuy_resp.status_code == 400
            assert rebuy_resp.json()["error"]["code"] == "ALREADY_ENROLLED"

        async with async_session_factory() as session:
            enroll_count = (
                await session.execute(
                    select(func.count(Enrollment.id)).where(
                        Enrollment.user_id == student.id,
                        Enrollment.course_id == paid_course.id,
                    )
                )
            ).scalar_one()
            assert enroll_count == 1
            notif_count = (
                await session.execute(
                    select(func.count(Notification.id)).where(
                        Notification.user_id == student.id,
                        Notification.type == NotificationType.PAYMENT,
                    )
                )
            ).scalar_one()
            assert notif_count == 1
    finally:
        await _cleanup(
            user_ids=[student.id],
            course_ids=[paid_course.id],
            category_ids=[category.id],
            instructor_ids=[instructor.id],
        )


@pytest.mark.asyncio
async def test_webhook_rolls_back_order_if_enrollment_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    student, token = await _create_user()
    category, instructor, paid_course = await _create_course(price=50000)

    monkeypatch.setattr(settings, "payos_client_id", "test-client-id")
    monkeypatch.setattr(settings, "payos_api_key", "test-api-key")
    monkeypatch.setattr(settings, "payos_checksum_key", TEST_CHECKSUM_KEY)

    async def fake_create_link(self: PayOSAdapter, **kwargs: object) -> PayOSPaymentLinkResult:
        order_code = int(kwargs["order_code"])  # type: ignore[arg-type]
        return PayOSPaymentLinkResult(
            order_code=order_code,
            payment_link_id=f"plink_{order_code}",
            checkout_url=f"https://pay.payos.vn/web/{order_code}",
            qr_code="000201",
            qr_code_url="https://img.vietqr.io/image/970422-123-compact2.png",
            bin="970422",
            account_number="123",
            account_name="TEST",
            amount=int(kwargs["amount"]),  # type: ignore[arg-type]
            description=str(kwargs["description"]),
            status="PENDING",
            expired_at=kwargs.get("expired_at"),  # type: ignore[arg-type]
        )

    monkeypatch.setattr(PayOSAdapter, "create_payment_link", fake_create_link)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            create_resp = await client.post(
                "/api/orders",
                json={"course_id": str(paid_course.id)},
                headers={"Authorization": f"Bearer {token}"},
            )
            order_data = create_resp.json()
            order_id = UUID(order_data["order_id"])
            order_code_int = int(order_data["order_code"])

            async def boom_enrollment(
                self: OrderRepository, user_id: UUID, course_id: UUID
            ) -> bool:
                raise RuntimeError("Simulated DB failure on enrollment")

            monkeypatch.setattr(
                OrderRepository,
                "create_paid_enrollment_idempotent",
                boom_enrollment,
            )

            webhook_data: dict[str, object] = {
                "orderCode": order_code_int,
                "amount": 50000,
                "description": f"DH{order_code_int}",
                "accountNumber": "123456",
                "reference": "FT_ROLLBACK",
                "transactionDateTime": "2026-12-12 00:15:00",
                "currency": "VND",
                "paymentLinkId": f"plink_{order_code_int}",
                "code": "00",
                "desc": "success",
            }
            with pytest.raises(RuntimeError, match="Simulated DB failure"):
                await client.post(
                    "/api/webhooks/payos",
                    json={
                        "code": "00",
                        "desc": "success",
                        "success": True,
                        "data": webhook_data,
                        "signature": _sign_payos_webhook(webhook_data),
                    },
                )

        async with async_session_factory() as session:
            db_order = (
                await session.execute(select(Order).where(Order.id == order_id))
            ).scalar_one()
            assert db_order.status == OrderStatus.PENDING
            assert db_order.paid_at is None
    finally:
        await _cleanup(
            user_ids=[student.id],
            course_ids=[paid_course.id],
            category_ids=[category.id],
            instructor_ids=[instructor.id],
        )


@pytest.mark.asyncio
async def test_cancel_ownership_expiry_and_late_webhook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    student1, token1 = await _create_user()
    student2, token2 = await _create_user()
    category, instructor, paid_course = await _create_course(price=99000)

    monkeypatch.setattr(settings, "payos_client_id", "test-client-id")
    monkeypatch.setattr(settings, "payos_api_key", "test-api-key")
    monkeypatch.setattr(settings, "payos_checksum_key", TEST_CHECKSUM_KEY)

    async def fake_create_link(self: PayOSAdapter, **kwargs: object) -> PayOSPaymentLinkResult:
        order_code = int(kwargs["order_code"])  # type: ignore[arg-type]
        return PayOSPaymentLinkResult(
            order_code=order_code,
            payment_link_id=f"plink_{order_code}",
            checkout_url=f"https://pay.payos.vn/web/{order_code}",
            qr_code="000201",
            qr_code_url="https://img.vietqr.io/image/970422-123-compact2.png",
            bin="970422",
            account_number="123",
            account_name="TEST",
            amount=int(kwargs["amount"]),  # type: ignore[arg-type]
            description=str(kwargs["description"]),
            status="PENDING",
            expired_at=kwargs.get("expired_at"),  # type: ignore[arg-type]
        )

    async def fake_cancel_link(
        self: PayOSAdapter, order_code_or_id: int | str, *, cancellation_reason: str | None = None
    ) -> PayOSPaymentStatusResult:
        return PayOSPaymentStatusResult(
            id=f"plink_{order_code_or_id}",
            order_code=int(order_code_or_id),
            amount=99000,
            amount_paid=0,
            amount_remaining=99000,
            status="CANCELLED",
            cancellation_reason=cancellation_reason,
        )

    monkeypatch.setattr(PayOSAdapter, "create_payment_link", fake_create_link)
    monkeypatch.setattr(PayOSAdapter, "cancel_payment_link", fake_cancel_link)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Order 1: cancel flow + ownership check
            r1 = await client.post(
                "/api/orders",
                json={"course_id": str(paid_course.id)},
                headers={"Authorization": f"Bearer {token1}"},
            )
            order1_id = UUID(r1.json()["order_id"])

            other_status = await client.get(
                f"/api/orders/{order1_id}/status",
                headers={"Authorization": f"Bearer {token2}"},
            )
            assert other_status.status_code == 403

            cancel1 = await client.put(
                f"/api/orders/{order1_id}/cancel",
                headers={"Authorization": f"Bearer {token1}"},
            )
            assert cancel1.status_code == 200
            assert cancel1.json()["status"] == "cancelled"

            cancel_again = await client.put(
                f"/api/orders/{order1_id}/cancel",
                headers={"Authorization": f"Bearer {token1}"},
            )
            assert cancel_again.status_code == 400
            assert cancel_again.json()["error"]["code"] == "ORDER_ALREADY_CANCELLED"

            # Order 2: overdue order rejected on late webhook & expired by worker
            r2 = await client.post(
                "/api/orders",
                json={"course_id": str(paid_course.id)},
                headers={"Authorization": f"Bearer {token1}"},
            )
            order2_id = UUID(r2.json()["order_id"])
            order2_code = int(r2.json()["order_code"])

            async with async_session_factory() as session:
                db_order2 = (
                    await session.execute(select(Order).where(Order.id == order2_id))
                ).scalar_one()
                db_order2.expires_at = datetime.now(timezone.utc) - timedelta(minutes=2)
                await session.commit()

            late_data: dict[str, object] = {
                "orderCode": order2_code,
                "amount": 99000,
                "description": f"DH{order2_code}",
                "accountNumber": "123456",
                "reference": "FT_LATE",
                "transactionDateTime": "2026-12-12 00:20:00",
                "currency": "VND",
                "paymentLinkId": f"plink_{order2_code}",
                "code": "00",
                "desc": "success",
            }
            late_resp = await client.post(
                "/api/webhooks/payos",
                json={
                    "code": "00",
                    "desc": "success",
                    "success": True,
                    "data": late_data,
                    "signature": _sign_payos_webhook(late_data),
                },
            )
            assert late_resp.status_code == 200
            assert late_resp.json() == {"received": True}

            poll2 = await client.get(
                f"/api/orders/{order2_id}/status",
                headers={"Authorization": f"Bearer {token1}"},
            )
            assert poll2.status_code == 200
            assert poll2.json()["status"] == "expired"

            # Order 3: worker expire_pending_orders transitions overdue pending orders
            r3 = await client.post(
                "/api/orders",
                json={"course_id": str(paid_course.id)},
                headers={"Authorization": f"Bearer {token1}"},
            )
            order3_id = UUID(r3.json()["order_id"])
            async with async_session_factory() as session:
                db_order3 = (
                    await session.execute(select(Order).where(Order.id == order3_id))
                ).scalar_one()
                db_order3.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
                await session.commit()

            expired_count = await expire_pending_orders()
            assert expired_count >= 1

            poll3 = await client.get(
                f"/api/orders/{order3_id}/status",
                headers={"Authorization": f"Bearer {token1}"},
            )
            assert poll3.status_code == 200
            assert poll3.json()["status"] == "expired"
    finally:
        await _cleanup(
            user_ids=[student1.id, student2.id],
            course_ids=[paid_course.id],
            category_ids=[category.id],
            instructor_ids=[instructor.id],
        )
