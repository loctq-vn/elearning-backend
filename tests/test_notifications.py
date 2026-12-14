"""Integration tests for Notifications module (F2.01 — Contract 08 §10; Doc 09 notifications)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import (
    Category,
    Chapter,
    Course,
    CourseStatus,
    Instructor,
    Lesson,
    Notification,
    NotificationType,
    PipelineStep,
    PipelineStepRecord,
    StepStatus,
    User,
    UserRole,
    Video,
    VideoOverallStatus,
)
from app.db.session import async_session_factory
from app.main import app
from app.modules.videos.repository import VideoRepository
from app.workers.video_pipeline import MAX_ATTEMPTS, VideoPipelineWorker


async def _create_user(
    *,
    role: UserRole = UserRole.STUDENT,
    is_locked: bool = False,
) -> tuple[User, str]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        user = User(
            id=uuid4(),
            full_name=f"Notify User {suffix}",
            email=f"notify_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=role,
            is_verified=True,
            is_locked=is_locked,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user, create_access_token(user.id)


async def _create_notification(
    *,
    user_id: UUID | None,
    title: str,
    content: str,
    notif_type: NotificationType = NotificationType.SYSTEM,
    is_read: bool = False,
    action_url: str | None = None,
    created_at: datetime | None = None,
) -> Notification:
    async with async_session_factory() as session:
        notif = Notification(
            id=uuid4(),
            user_id=user_id,
            title=title,
            content=content,
            type=notif_type,
            is_read=is_read,
            action_url=action_url,
            created_at=created_at or datetime.now(timezone.utc),
        )
        session.add(notif)
        await session.commit()
        await session.refresh(notif)
        return notif


async def _cleanup(
    *,
    notification_ids: list[UUID] | None = None,
    user_ids: list[UUID] | None = None,
    course_ids: list[UUID] | None = None,
    category_ids: list[UUID] | None = None,
    instructor_ids: list[UUID] | None = None,
) -> None:
    async with async_session_factory() as session:
        if notification_ids:
            await session.execute(
                delete(Notification).where(Notification.id.in_(notification_ids))
            )
        if course_ids:
            await session.execute(delete(Course).where(Course.id.in_(course_ids)))
        if category_ids:
            await session.execute(delete(Category).where(Category.id.in_(category_ids)))
        if instructor_ids:
            await session.execute(delete(Instructor).where(Instructor.id.in_(instructor_ids)))
        if user_ids:
            await session.execute(delete(User).where(User.id.in_(user_ids)))
        await session.commit()


@pytest.mark.asyncio
async def test_notifications_require_auth_and_active_user() -> None:
    """§10.1–10.3 require valid JWT and non-locked account."""
    locked_user, locked_token = await _create_user(is_locked=True)
    fake_id = uuid4()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for method, path in (
                ("GET", "/api/notifications/unread-count"),
                ("GET", "/api/notifications"),
                ("PUT", f"/api/notifications/{fake_id}/read"),
            ):
                unauth = await client.request(method, path)
                assert unauth.status_code == 401
                assert unauth.json()["error"]["code"] == "UNAUTHORIZED"

                locked = await client.request(
                    method,
                    path,
                    headers={"Authorization": f"Bearer {locked_token}"},
                )
                assert locked.status_code == 403
                assert locked.json()["error"]["code"] == "FORBIDDEN"
    finally:
        await _cleanup(user_ids=[locked_user.id])


@pytest.mark.asyncio
async def test_unread_count_list_pagination_and_body_mapping() -> None:
    """§10.1 & §10.2 return user + broadcast notifications, newest first, with `body` field."""
    student, token = await _create_user(role=UserRole.STUDENT)
    other_user, _ = await _create_user(role=UserRole.STUDENT)
    created_notif_ids: list[UUID] = []

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Measure baseline (in case shared DB already holds unrelated broadcast notifications)
            baseline_unread_resp = await client.get(
                "/api/notifications/unread-count",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert baseline_unread_resp.status_code == 200
            baseline_unread = baseline_unread_resp.json()["count"]

            baseline_list_resp = await client.get(
                "/api/notifications",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert baseline_list_resp.status_code == 200
            baseline_total = baseline_list_resp.json()["total"]

            now = datetime.now(timezone.utc)
            n1 = await _create_notification(
                user_id=student.id,
                title="Thanh toán thành công",
                content="Đơn hàng #101 đã được xác nhận.",
                notif_type=NotificationType.PAYMENT,
                is_read=False,
                action_url="/my-courses",
                created_at=now + timedelta(minutes=10),
            )
            n2 = await _create_notification(
                user_id=student.id,
                title="Bài tập mới",
                content="Bài tập cuối bài 1 đã sẵn sàng.",
                notif_type=NotificationType.EXERCISE,
                is_read=True,
                action_url="/exercises/1",
                created_at=now + timedelta(minutes=20),
            )
            n3 = await _create_notification(
                user_id=None,
                title="Thông báo hệ thống",
                content="Bảo trì định kỳ lúc 02:00.",
                notif_type=NotificationType.SYSTEM,
                is_read=False,
                action_url=None,
                created_at=now + timedelta(minutes=30),
            )
            n_other = await _create_notification(
                user_id=other_user.id,
                title="Riêng tư người khác",
                content="Không được phép hiển thị.",
                notif_type=NotificationType.COURSE,
                is_read=False,
            )
            created_notif_ids.extend([n1.id, n2.id, n3.id, n_other.id])

            # 1. Unread count = baseline + 2 (n1 + n3; n2 is read, n_other belongs to other_user)
            unread_resp = await client.get(
                "/api/notifications/unread-count",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert unread_resp.status_code == 200
            assert unread_resp.json() == {"count": baseline_unread + 2}

            # 2. List page 1 with page_size=2 -> newest first: n3, n2
            page1_resp = await client.get(
                "/api/notifications",
                params={"page": 1, "page_size": 2},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert page1_resp.status_code == 200, page1_resp.text
            page1 = page1_resp.json()
            assert page1["total"] == baseline_total + 3
            assert page1["page"] == 1
            assert page1["page_size"] == 2
            assert page1["total_pages"] >= 2
            assert len(page1["data"]) == 2

            first_item, second_item = page1["data"][0], page1["data"][1]
            assert first_item["id"] == str(n3.id)
            assert first_item["title"] == "Thông báo hệ thống"
            assert first_item["body"] == "Bảo trì định kỳ lúc 02:00."
            assert "content" not in first_item
            assert first_item["type"] == "system"
            assert first_item["is_read"] is False
            assert first_item["action_url"] is None
            assert "created_at" in first_item

            assert second_item["id"] == str(n2.id)
            assert second_item["type"] == "exercise"
            assert second_item["is_read"] is True

            # 3. List page 2 -> contains n1 and excludes n_other
            page2_resp = await client.get(
                "/api/notifications",
                params={"page": 2, "page_size": 2},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert page2_resp.status_code == 200
            page2_ids = [item["id"] for item in page2_resp.json()["data"]]
            assert str(n1.id) in page2_ids
            assert str(n_other.id) not in page2_ids

            # 4. Invalid pagination -> 400 VALIDATION_ERROR
            bad_page = await client.get(
                "/api/notifications",
                params={"page": 0},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert bad_page.status_code == 400
            assert bad_page.json()["error"]["code"] == "VALIDATION_ERROR"
    finally:
        await _cleanup(
            notification_ids=created_notif_ids,
            user_ids=[student.id, other_user.id],
        )


@pytest.mark.asyncio
async def test_mark_notification_read_ownership_and_idempotency() -> None:
    """§10.3 marks own/broadcast notification as read, is idempotent, and rejects others/missing."""
    student, student_token = await _create_user(role=UserRole.STUDENT)
    admin, admin_token = await _create_user(role=UserRole.ADMIN)
    created_notif_ids: list[UUID] = []

    try:
        own_notif = await _create_notification(
            user_id=student.id,
            title="Khóa học sẵn sàng",
            content="Bạn có thể bắt đầu học ngay.",
            notif_type=NotificationType.COURSE,
            is_read=False,
        )
        broadcast_notif = await _create_notification(
            user_id=None,
            title="Thông báo chung",
            content="Tính năng AI Trợ giảng đã cập nhật.",
            notif_type=NotificationType.SYSTEM,
            is_read=False,
        )
        admin_notif = await _create_notification(
            user_id=admin.id,
            title="Thông báo riêng admin",
            content="Chỉ admin mới đọc được.",
            notif_type=NotificationType.SYSTEM,
            is_read=False,
        )
        created_notif_ids.extend([own_notif.id, broadcast_notif.id, admin_notif.id])

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            before_count = (
                await client.get(
                    "/api/notifications/unread-count",
                    headers={"Authorization": f"Bearer {student_token}"},
                )
            ).json()["count"]

            # Mark own notification as read
            mark_own = await client.put(
                f"/api/notifications/{own_notif.id}/read",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert mark_own.status_code == 200
            assert mark_own.json() == {"message": "OK"}

            after_own = (
                await client.get(
                    "/api/notifications/unread-count",
                    headers={"Authorization": f"Bearer {student_token}"},
                )
            ).json()["count"]
            assert after_own == before_count - 1

            # Idempotent repeat call
            mark_again = await client.put(
                f"/api/notifications/{own_notif.id}/read",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert mark_again.status_code == 200
            assert mark_again.json() == {"message": "OK"}

            # Mark broadcast notification as read
            mark_broadcast = await client.put(
                f"/api/notifications/{broadcast_notif.id}/read",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert mark_broadcast.status_code == 200
            assert mark_broadcast.json() == {"message": "OK"}

            after_broadcast = (
                await client.get(
                    "/api/notifications/unread-count",
                    headers={"Authorization": f"Bearer {student_token}"},
                )
            ).json()["count"]
            assert after_broadcast == before_count - 2

            # Student cannot mark admin's private notification -> 403 FORBIDDEN
            forbidden = await client.put(
                f"/api/notifications/{admin_notif.id}/read",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert forbidden.status_code == 403
            assert forbidden.json()["error"]["code"] == "FORBIDDEN"

            # Admin can mark own notification -> 200 OK
            admin_mark = await client.put(
                f"/api/notifications/{admin_notif.id}/read",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            assert admin_mark.status_code == 200
            assert admin_mark.json() == {"message": "OK"}

            # Missing notification -> 404 NOT_FOUND
            missing = await client.put(
                f"/api/notifications/{uuid4()}/read",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert missing.status_code == 404
            assert missing.json()["error"]["code"] == "NOT_FOUND"
    finally:
        await _cleanup(
            notification_ids=created_notif_ids,
            user_ids=[student.id, admin.id],
        )


@pytest.mark.asyncio
async def test_course_publish_and_free_enrollment_generate_notifications() -> None:
    """Publishing a course creates broadcast notification; free enroll creates student notification."""
    admin, admin_token = await _create_user(role=UserRole.ADMIN)
    student, student_token = await _create_user(role=UserRole.STUDENT)
    suffix = uuid4().hex[:6]

    created_course_ids: list[UUID] = []
    created_category_ids: list[UUID] = []
    created_instructor_ids: list[UUID] = []
    created_notif_ids: list[UUID] = []

    try:
        async with async_session_factory() as session:
            category = Category(name=f"Cat Notify {suffix}", slug=f"cat-notify-{suffix}")
            instructor = Instructor(name=f"Inst Notify {suffix}", title="Giảng viên", is_active=True)
            session.add_all([category, instructor])
            await session.flush()

            course = Course(
                title=f"Khóa học Notify {suffix}",
                description="Khóa học kiểm thử thông báo tự động",
                category_id=category.id,
                instructor_id=instructor.id,
                price=0,
                status=CourseStatus.DRAFT,
                created_by=admin.id,
            )
            session.add(course)
            await session.flush()

            chapter = Chapter(course_id=course.id, title="Chương 1", order_index=0)
            session.add(chapter)
            await session.flush()

            lesson = Lesson(
                chapter_id=chapter.id,
                course_id=course.id,
                title="Bài 1",
                order_index=0,
            )
            session.add(lesson)
            await session.commit()

            created_course_ids.append(course.id)
            created_category_ids.append(category.id)
            created_instructor_ids.append(instructor.id)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # 1. Admin publishes course -> broadcast notification
            pub_resp = await client.put(
                f"/api/admin/courses/{course.id}",
                headers={"Authorization": f"Bearer {admin_token}"},
                data={"status": "published"},
            )
            assert pub_resp.status_code == 200, pub_resp.text

            # 2. Student enrolls in free course -> personal notification
            enroll_resp = await client.post(
                f"/api/courses/{course.id}/enroll",
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert enroll_resp.status_code == 201, enroll_resp.text

            list_resp = await client.get(
                "/api/notifications",
                params={"page": 1, "page_size": 20},
                headers={"Authorization": f"Bearer {student_token}"},
            )
            assert list_resp.status_code == 200
            items = list_resp.json()["data"]

            matching_action_url = f"/courses/{course.id}"
            course_notifs = [item for item in items if item["action_url"] == matching_action_url]
            titles = {item["title"] for item in course_notifs}
            assert "Khóa học mới vừa xuất bản" in titles
            assert "Ghi danh khóa học thành công" in titles
            created_notif_ids.extend(UUID(item["id"]) for item in course_notifs)
    finally:
        await _cleanup(
            notification_ids=created_notif_ids,
            course_ids=created_course_ids,
            category_ids=created_category_ids,
            instructor_ids=created_instructor_ids,
            user_ids=[admin.id, student.id],
        )


@pytest.mark.asyncio
async def test_video_pipeline_completion_and_failure_notify_admins() -> None:
    """Video pipeline completion and permanent failure create system notifications for admins."""
    admin, admin_token = await _create_user(role=UserRole.ADMIN)
    student, student_token = await _create_user(role=UserRole.STUDENT)
    suffix = uuid4().hex[:6]

    created_course_ids: list[UUID] = []
    created_category_ids: list[UUID] = []
    created_notif_ids: list[UUID] = []

    try:
        async with async_session_factory() as session:
            cat = Category(name=f"Pipe Notify {suffix}", slug=f"pipe-notify-{suffix}")
            session.add(cat)
            await session.flush()

            course = Course(
                title=f"Pipe Notify Course {suffix}",
                category_id=cat.id,
                price=0,
                status=CourseStatus.DRAFT,
                created_by=admin.id,
            )
            session.add(course)
            await session.flush()

            chapter = Chapter(course_id=course.id, title="Ch 1", order_index=0)
            session.add(chapter)
            await session.flush()

            lesson = Lesson(
                chapter_id=chapter.id,
                course_id=course.id,
                title="Lesson 1",
                order_index=0,
            )
            session.add(lesson)
            await session.flush()

            video = Video(
                id=uuid4(),
                lesson_id=lesson.id,
                original_filename=f"notify_demo_{suffix}.mp4",
                file_size_bytes=1024,
                mime_type="video/mp4",
                overall_status=VideoOverallStatus.PROCESSING,
            )
            session.add(video)
            await session.flush()

            steps = [
                PipelineStepRecord(
                    id=uuid4(),
                    video_id=video.id,
                    step=step_name,
                    status=StepStatus.COMPLETED,
                    progress=100.0,
                )
                for step_name in (
                    PipelineStep.UPLOAD,
                    PipelineStep.TRANSCODE,
                    PipelineStep.TRANSCRIBE,
                    PipelineStep.INDEX,
                )
            ]
            session.add_all(steps)
            await session.commit()

            created_course_ids.append(course.id)
            created_category_ids.append(cat.id)

        # 1. Trigger pipeline completion notification
        worker = VideoPipelineWorker(
            storage=MagicMock(),
            ffmpeg=MagicMock(),
            whisper=MagicMock(),
            reindex_worker=MagicMock(),
        )
        async with async_session_factory() as session:
            repo = VideoRepository(session)
            await worker._check_video_completion(repo, video.id)
            await session.commit()

        # 2. Trigger permanent failure notification on a fresh step
        async with async_session_factory() as session:
            # Set transcode step to PENDING at MAX_ATTEMPTS - 1; claiming it makes attempt_count == MAX_ATTEMPTS
            transcode_step = (
                await session.execute(
                    select(PipelineStepRecord).where(
                        PipelineStepRecord.video_id == video.id,
                        PipelineStepRecord.step == PipelineStep.TRANSCODE,
                    )
                )
            ).scalar_one()
            transcode_step.status = StepStatus.PENDING
            transcode_step.attempt_count = MAX_ATTEMPTS - 1
            transcode_step.next_attempt_at = None
            await session.commit()

        async def _boom(*_args, **_kwargs) -> None:
            raise RuntimeError("FFmpeg crashed")

        worker._handle_transcode_step = _boom  # type: ignore[method-assign]
        processed = await worker._process_next_job(video_id=video.id)
        assert processed is True

        async with async_session_factory() as session:
            notifs = list(
                (
                    await session.execute(
                        select(Notification).where(
                            Notification.action_url == f"/admin/pipeline/{video.id}"
                        )
                    )
                )
                .scalars()
                .all()
            )
            created_notif_ids.extend(n.id for n in notifs)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            admin_list = (
                await client.get(
                    "/api/notifications",
                    params={"page": 1, "page_size": 20},
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
            ).json()["data"]
            admin_titles = {
                item["title"]
                for item in admin_list
                if item["action_url"] == f"/admin/pipeline/{video.id}"
            }
            assert "Xử lý video hoàn tất" in admin_titles
            assert "Xử lý video thất bại" in admin_titles

            # Students must NOT receive internal admin pipeline notifications
            student_list = (
                await client.get(
                    "/api/notifications",
                    params={"page": 1, "page_size": 20},
                    headers={"Authorization": f"Bearer {student_token}"},
                )
            ).json()["data"]
            assert all(
                item["action_url"] != f"/admin/pipeline/{video.id}" for item in student_list
            )
    finally:
        await _cleanup(
            notification_ids=created_notif_ids,
            course_ids=created_course_ids,
            category_ids=created_category_ids,
            user_ids=[admin.id, student.id],
        )


@pytest.mark.asyncio
async def test_notifications_debug_error_hook_staging_and_production_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """X-Debug-Notification-Error simulates 401/403/429/500 outside production."""
    from app.modules.notifications import router as notif_router_mod

    student, token = await _create_user(role=UserRole.STUDENT)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            monkeypatch.setattr(notif_router_mod.settings, "app_env", "staging")

            for status_val, expected_code in (
                ("401", "UNAUTHORIZED"),
                ("403", "FORBIDDEN"),
                ("429", "RATE_LIMITED"),
                ("500", "INTERNAL_ERROR"),
            ):
                resp = await client.get(
                    "/api/notifications",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "X-Debug-Notification-Error": status_val,
                    },
                )
                assert resp.status_code == int(status_val)
                assert resp.json()["error"]["code"] == expected_code
                if status_val == "429":
                    assert resp.headers.get("Retry-After") == "30"

            # Production ignores the debug header completely
            monkeypatch.setattr(notif_router_mod.settings, "app_env", "production")
            resp_prod = await client.get(
                "/api/notifications/unread-count",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Debug-Notification-Error": "500",
                },
            )
            assert resp_prod.status_code == 200
            assert "count" in resp_prod.json()
    finally:
        await _cleanup(user_ids=[student.id])
