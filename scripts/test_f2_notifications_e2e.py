"""End-to-End Verification & Sample Data Handover Script for F2 Notifications (F2.01–F2.02).

Provides two modes:
  1. ``--seed-sample``: Idempotently creates sample notifications across all types
     (``course``, ``payment``, ``exercise``, ``system``), including unread, read,
     with/without ``action_url``, and a broadcast notification for FE testing.
  2. Default / ``--verify``: Runs an automated E2E verification of Contract 08 §10.1–10.3
     (unread-count, paginated list with ``body`` field, mark-as-read & read-state update,
     idempotency, 403/404 handling) against either local ASGI app or remote ``--base-url``.

Usage:
  python scripts/test_f2_notifications_e2e.py --seed-sample
  python scripts/test_f2_notifications_e2e.py --verify
  python scripts/test_f2_notifications_e2e.py --verify --base-url https://staging.example.com
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from sqlalchemy import delete, select

from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import Notification, NotificationType, User, UserRole
from app.db.session import async_session_factory
from app.main import app

SAMPLE_BROADCAST_TITLE = "[Mẫu F2] Chào mừng đến với nền tảng E-Learning AI"


async def _upsert_sample_notification(
    session,
    *,
    user_id: UUID | None,
    title: str,
    content: str,
    notif_type: NotificationType,
    is_read: bool,
    action_url: str | None,
    created_at: datetime,
) -> Notification:
    stmt = select(Notification).where(Notification.title == title)
    if user_id is None:
        stmt = stmt.where(Notification.user_id.is_(None))
    else:
        stmt = stmt.where(Notification.user_id == user_id)

    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing is not None:
        existing.content = content
        existing.type = notif_type
        existing.is_read = is_read
        existing.action_url = action_url
        return existing

    notif = Notification(
        user_id=user_id,
        title=title,
        content=content,
        type=notif_type,
        is_read=is_read,
        action_url=action_url,
        created_at=created_at,
    )
    session.add(notif)
    await session.flush()
    return notif


async def seed_sample_notifications(target_email: str | None = None) -> dict[str, object]:
    """Idempotently seed sample notifications for FE integration & testing."""
    async with async_session_factory() as session:
        user: User | None = None
        if target_email:
            user = (
                await session.execute(
                    select(User).where(User.email == target_email.strip().lower())
                )
            ).scalar_one_or_none()
        if user is None:
            user = (
                await session.execute(
                    select(User).where(User.is_locked.is_(False)).order_by(User.created_at.asc()).limit(1)
                )
            ).scalar_one_or_none()

        now = datetime.now(timezone.utc)
        seeded_ids: list[str] = []

        broadcast = await _upsert_sample_notification(
            session,
            user_id=None,
            title=SAMPLE_BROADCAST_TITLE,
            content="Khám phá các khóa học tích hợp AI Trợ giảng mới nhất ngay hôm nay.",
            notif_type=NotificationType.SYSTEM,
            is_read=False,
            action_url="/courses",
            created_at=now - timedelta(minutes=5),
        )
        seeded_ids.append(str(broadcast.id))

        if user is not None:
            samples = [
                (
                    "[Mẫu F2] Ghi danh khóa học thành công",
                    "Bạn đã ghi danh thành công khóa học FastAPI & SQLAlchemy Thực Chiến.",
                    NotificationType.COURSE,
                    False,
                    "/my-courses",
                    now - timedelta(minutes=15),
                ),
                (
                    "[Mẫu F2] Thanh toán đơn hàng hoàn tất",
                    "Đơn hàng #DEMO-2026 đã được xác nhận thành công.",
                    NotificationType.PAYMENT,
                    False,
                    "/my-courses",
                    now - timedelta(minutes=30),
                ),
                (
                    "[Mẫu F2] Bài tập mới cần hoàn thành",
                    "Bài tập cuối bài đã sẵn sàng để bạn kiểm tra kiến thức.",
                    NotificationType.EXERCISE,
                    True,
                    None,
                    now - timedelta(hours=2),
                ),
            ]
            for title, content, n_type, is_read, action_url, created_at in samples:
                rec = await _upsert_sample_notification(
                    session,
                    user_id=user.id,
                    title=title,
                    content=content,
                    notif_type=n_type,
                    is_read=is_read,
                    action_url=action_url,
                    created_at=created_at,
                )
                seeded_ids.append(str(rec.id))

        await session.commit()
        return {
            "target_user_email": user.email if user else None,
            "seeded_notification_ids": seeded_ids,
        }


async def run_e2e_verification(base_url: str | None) -> None:
    """Verify F2.01–F2.02 endpoints (unread-count, pagination, read-state) and clean up."""
    suffix = uuid4().hex[:8]
    user_ids: list[UUID] = []
    notif_ids: list[UUID] = []

    async with async_session_factory() as session:
        student_a = User(
            id=uuid4(),
            full_name=f"F2 E2E Student A {suffix}",
            email=f"f2_e2e_a_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=UserRole.STUDENT,
            is_verified=True,
            is_locked=False,
        )
        student_b = User(
            id=uuid4(),
            full_name=f"F2 E2E Student B {suffix}",
            email=f"f2_e2e_b_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=UserRole.STUDENT,
            is_verified=True,
            is_locked=False,
        )
        session.add_all([student_a, student_b])
        await session.flush()

        now = datetime.now(timezone.utc)
        n_a1 = Notification(
            id=uuid4(),
            user_id=student_a.id,
            title="F2 Verify Unread 1",
            content="Nội dung thông báo chưa đọc 1",
            type=NotificationType.COURSE,
            is_read=False,
            action_url="/courses/demo",
            created_at=now - timedelta(seconds=30),
        )
        n_a2 = Notification(
            id=uuid4(),
            user_id=student_a.id,
            title="F2 Verify Unread 2",
            content="Nội dung thông báo chưa đọc 2",
            type=NotificationType.PAYMENT,
            is_read=False,
            action_url=None,
            created_at=now - timedelta(seconds=20),
        )
        n_a3 = Notification(
            id=uuid4(),
            user_id=student_a.id,
            title="F2 Verify Read 3",
            content="Nội dung thông báo đã đọc",
            type=NotificationType.EXERCISE,
            is_read=True,
            action_url="/exercises/demo",
            created_at=now - timedelta(seconds=10),
        )
        n_b1 = Notification(
            id=uuid4(),
            user_id=student_b.id,
            title="F2 Verify Other User",
            content="Không thuộc về Student A",
            type=NotificationType.SYSTEM,
            is_read=False,
        )
        session.add_all([n_a1, n_a2, n_a3, n_b1])
        await session.commit()

        user_ids.extend([student_a.id, student_b.id])
        notif_ids.extend([n_a1.id, n_a2.id, n_a3.id, n_b1.id])

    token_a = create_access_token(student_a.id)

    client_kwargs = (
        {"base_url": base_url}
        if base_url
        else {"transport": httpx.ASGITransport(app=app), "base_url": "http://test"}
    )

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            # 1. Check OpenAPI exposes §10 endpoints
            openapi = (await client.get("/openapi.json")).json()
            for expected_path in (
                "/api/notifications/unread-count",
                "/api/notifications",
                "/api/notifications/{notification_id}/read",
            ):
                assert expected_path in openapi["paths"], f"Missing {expected_path} in OpenAPI"

            headers_a = {"Authorization": f"Bearer {token_a}"}

            # 2. Check initial unread count (at least 2 from n_a1, n_a2)
            unread_before = (await client.get("/api/notifications/unread-count", headers=headers_a))
            assert unread_before.status_code == 200, unread_before.text
            count_before = unread_before.json()["count"]
            assert count_before >= 2

            # 3. Check paginated list & response shape (page_size=2)
            page1 = await client.get(
                "/api/notifications",
                params={"page": 1, "page_size": 2},
                headers=headers_a,
            )
            assert page1.status_code == 200, page1.text
            p1_body = page1.json()
            assert {"data", "total", "page", "page_size", "total_pages"} <= set(p1_body.keys())
            assert p1_body["page"] == 1
            assert p1_body["page_size"] == 2
            assert p1_body["total"] >= 3
            assert len(p1_body["data"]) == 2
            for item in p1_body["data"]:
                assert {"id", "title", "body", "type", "is_read", "action_url", "created_at"} <= set(
                    item.keys()
                )
                assert "content" not in item

            # 4. Mark n_a1 as read -> unread count decreases by 1
            read_resp = await client.put(
                f"/api/notifications/{n_a1.id}/read",
                headers=headers_a,
            )
            assert read_resp.status_code == 200, read_resp.text
            assert read_resp.json() == {"message": "OK"}

            unread_after = await client.get("/api/notifications/unread-count", headers=headers_a)
            assert unread_after.status_code == 200
            assert unread_after.json()["count"] == count_before - 1

            # 5. Idempotent re-read
            read_again = await client.put(
                f"/api/notifications/{n_a1.id}/read",
                headers=headers_a,
            )
            assert read_again.status_code == 200
            assert read_again.json() == {"message": "OK"}

            # 6. Cross-user protection -> 403, missing -> 404
            forbidden = await client.put(
                f"/api/notifications/{n_b1.id}/read",
                headers=headers_a,
            )
            assert forbidden.status_code == 403
            missing = await client.put(
                f"/api/notifications/{uuid4()}/read",
                headers=headers_a,
            )
            assert missing.status_code == 404

        print("E2E_VERIFY_OK: All F2.01-F2.02 notification assertions passed.")
    finally:
        async with async_session_factory() as session:
            if notif_ids:
                await session.execute(delete(Notification).where(Notification.id.in_(notif_ids)))
            if user_ids:
                await session.execute(delete(User).where(User.id.in_(user_ids)))
            await session.commit()


async def main() -> None:
    parser = argparse.ArgumentParser(description="F2 Notifications seed & E2E verification.")
    parser.add_argument("--seed-sample", action="store_true", help="Seed sample notifications")
    parser.add_argument("--email", default=None, help="Optional target user email for --seed-sample")
    parser.add_argument("--verify", action="store_true", help="Run E2E verification flow")
    parser.add_argument("--base-url", default=None, help="Optional remote staging URL")
    args = parser.parse_args()

    if not args.seed_sample and not args.verify:
        args.verify = True

    if args.seed_sample:
        seeded = await seed_sample_notifications(args.email)
        print("SEEDED_SAMPLE_NOTIFICATIONS:")
        print(json.dumps(seeded, indent=2, ensure_ascii=False))

    if args.verify:
        await run_e2e_verification(args.base_url)


if __name__ == "__main__":
    asyncio.run(main())
