"""Integration tests for Admin Transcript APIs, Versioning & Reindex Trigger (D2.01-D2.03)."""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import (
    Category,
    Chapter,
    Course,
    CourseStatus,
    Lesson,
    LessonChunk,
    PipelineStep,
    PipelineStepRecord,
    StepStatus,
    Transcript,
    TranscriptSegment,
    User,
    UserRole,
    Video,
    VideoOverallStatus,
)
from app.db.session import async_session_factory
from app.main import app
from app.workers.reindex import ReindexWorker


async def _create_user(role: UserRole) -> tuple[User, str]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        user = User(
            id=uuid4(),
            full_name=f"User {suffix}",
            email=f"transcript_api_{role.value}_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=role,
            is_verified=True,
            is_locked=False,
        )
        session.add(user)
        await session.commit()
        return user, create_access_token(user.id)


async def _setup_lesson_with_transcript(
    *, with_chunk: bool = False, with_transcript: bool = True
) -> tuple[Lesson, Video, Transcript | None]:
    suffix = uuid4().hex[:6]
    async with async_session_factory() as session:
        cat = Category(name=f"Cat T {suffix}", slug=f"cat-t-{suffix}")
        session.add(cat)
        await session.flush()

        course = Course(
            title=f"Course T {suffix}",
            price=0,
            status=CourseStatus.PUBLISHED,
            category_id=cat.id,
        )
        session.add(course)
        await session.flush()

        chapter = Chapter(course_id=course.id, title="Chapter 1", order_index=0)
        session.add(chapter)
        await session.flush()

        lesson = Lesson(
            course_id=course.id,
            chapter_id=chapter.id,
            title=f"Lesson T {suffix}",
            order_index=0,
            duration_seconds=180.0,
            is_trial_allowed=True,
        )
        session.add(lesson)
        await session.flush()

        video = Video(
            id=uuid4(),
            lesson_id=lesson.id,
            original_filename="lecture.mp4",
            file_size_bytes=4096,
            mime_type="video/mp4",
            hls_master_url=f"https://cdn.example.com/hls/{uuid4()}/master.m3u8",
            duration_seconds=180.0,
            overall_status=VideoOverallStatus.COMPLETED,
        )
        session.add(video)
        await session.flush()

        for step_enum in (
            PipelineStep.UPLOAD,
            PipelineStep.TRANSCODE,
            PipelineStep.TRANSCRIBE,
            PipelineStep.INDEX,
        ):
            session.add(
                PipelineStepRecord(
                    id=uuid4(),
                    video_id=video.id,
                    step=step_enum,
                    status=StepStatus.COMPLETED,
                    progress=100.0,
                )
            )

        transcript: Transcript | None = None
        if with_transcript:
            transcript = Transcript(
                id=uuid4(),
                lesson_id=lesson.id,
                video_id=video.id,
                language="vi",
                version=1,
            )
            session.add(transcript)
            await session.flush()

            session.add_all(
                [
                    TranscriptSegment(
                        transcript_id=transcript.id,
                        segment_index=0,
                        start_time=0.0,
                        end_time=4.5,
                        text="Chào mừng các bạn đến với bài học.",
                    ),
                    TranscriptSegment(
                        transcript_id=transcript.id,
                        segment_index=1,
                        start_time=4.5,
                        end_time=9.0,
                        text="Hôm nay chúng ta học về FastAPI.",
                    ),
                ]
            )

            if with_chunk:
                session.add(
                    LessonChunk(
                        id=uuid4(),
                        lesson_id=lesson.id,
                        transcript_id=transcript.id,
                        transcript_version=1,
                        chunk_index=0,
                        text="Chào mừng các bạn đến với bài học. Hôm nay chúng ta học về FastAPI.",
                        start_time=0.0,
                        end_time=9.0,
                        chunk_config_version="c1",
                        is_active=True,
                    )
                )

        await session.commit()
        return lesson, video, transcript


@pytest.mark.asyncio
async def test_admin_get_transcript_permissions_and_not_found() -> None:
    """GET /api/admin/lessons/{id}/transcript enforces Admin role and 404 cases (Contract 08 §9.6a)."""
    _, student_token = await _create_user(UserRole.STUDENT)
    _, admin_token = await _create_user(UserRole.ADMIN)
    lesson_no_t, _, _ = await _setup_lesson_with_transcript(with_transcript=False)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        res_unauth = await ac.get(f"/api/admin/lessons/{lesson_no_t.id}/transcript")
        assert res_unauth.status_code == 401

        res_student = await ac.get(
            f"/api/admin/lessons/{lesson_no_t.id}/transcript",
            headers={"Authorization": f"Bearer {student_token}"},
        )
        assert res_student.status_code == 403
        assert res_student.json()["error"]["code"] == "FORBIDDEN"

        res_missing_lesson = await ac.get(
            f"/api/admin/lessons/{uuid4()}/transcript",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert res_missing_lesson.status_code == 404
        assert res_missing_lesson.json()["error"]["code"] == "LESSON_NOT_FOUND"

        res_missing_t = await ac.get(
            f"/api/admin/lessons/{lesson_no_t.id}/transcript",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert res_missing_t.status_code == 404
        assert res_missing_t.json()["error"]["code"] == "TRANSCRIPT_NOT_FOUND"


@pytest.mark.asyncio
async def test_admin_get_transcript_success() -> None:
    """GET /api/admin/lessons/{id}/transcript returns transcript_id, segments and hls_stream_url."""
    _, admin_token = await _create_user(UserRole.ADMIN)
    lesson, video, transcript = await _setup_lesson_with_transcript()
    assert transcript is not None

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.get(
            f"/api/admin/lessons/{lesson.id}/transcript",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["transcript_id"] == str(transcript.id)
        assert body["lesson_id"] == str(lesson.id)
        assert body["hls_stream_url"] == video.hls_master_url
        assert body["segments"] == [
            {"start": 0.0, "end": 4.5, "text": "Chào mừng các bạn đến với bài học."},
            {"start": 4.5, "end": 9.0, "text": "Hôm nay chúng ta học về FastAPI."},
        ]


@pytest.mark.asyncio
async def test_admin_update_transcript_validation_errors() -> None:
    """PUT /api/admin/transcripts/{id} rejects invalid timestamps and text bounds with 400."""
    _, student_token = await _create_user(UserRole.STUDENT)
    _, admin_token = await _create_user(UserRole.ADMIN)
    _, _, transcript = await _setup_lesson_with_transcript()
    assert transcript is not None

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        res_forbidden = await ac.put(
            f"/api/admin/transcripts/{transcript.id}",
            json={"segments": [{"start": 0.0, "end": 2.0, "text": "Test"}]},
            headers={"Authorization": f"Bearer {student_token}"},
        )
        assert res_forbidden.status_code == 403

        res_not_found = await ac.put(
            f"/api/admin/transcripts/{uuid4()}",
            json={"segments": [{"start": 0.0, "end": 2.0, "text": "Test"}]},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert res_not_found.status_code == 404

        res_bad_time = await ac.put(
            f"/api/admin/transcripts/{transcript.id}",
            json={"segments": [{"start": 5.0, "end": 5.0, "text": "Lỗi mốc thời gian"}]},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert res_bad_time.status_code == 400
        assert res_bad_time.json()["error"]["code"] == "VALIDATION_ERROR"

        res_empty_text = await ac.put(
            f"/api/admin/transcripts/{transcript.id}",
            json={"segments": [{"start": 0.0, "end": 2.0, "text": "   "}]},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert res_empty_text.status_code == 400
        assert res_empty_text.json()["error"]["code"] == "VALIDATION_ERROR"

        res_long_text = await ac.put(
            f"/api/admin/transcripts/{transcript.id}",
            json={"segments": [{"start": 0.0, "end": 2.0, "text": "a" * 1001}]},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert res_long_text.status_code == 400
        assert res_long_text.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_update_transcript_timestamp_only_does_not_bump_version_or_reindex() -> None:
    """Spec 11 §5.3: Changing only timestamps updates segments without bumping version or reindexing."""
    _, admin_token = await _create_user(UserRole.ADMIN)
    lesson, video, transcript = await _setup_lesson_with_transcript()
    assert transcript is not None

    payload = {
        "segments": [
            {"start": 0.2, "end": 4.7, "text": "Chào mừng các bạn đến với bài học."},
            {"start": 4.7, "end": 9.3, "text": "Hôm nay chúng ta học về FastAPI."},
        ]
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.put(
            f"/api/admin/transcripts/{transcript.id}",
            json=payload,
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert res.status_code == 200
        assert res.json() == {
            "message": "Transcript đã cập nhật.",
            "reindexing_triggered": False,
        }

    async with async_session_factory() as session:
        t_row = (
            await session.execute(select(Transcript).where(Transcript.id == transcript.id))
        ).scalar_one()
        assert t_row.version == 1

        index_step = (
            await session.execute(
                select(PipelineStepRecord).where(
                    PipelineStepRecord.video_id == video.id,
                    PipelineStepRecord.step == PipelineStep.INDEX,
                )
            )
        ).scalar_one()
        assert index_step.status == StepStatus.COMPLETED


@pytest.mark.asyncio
async def test_update_transcript_text_bumps_version_triggers_reindex_and_preserves_playback() -> None:
    """Spec 11 §11.2, BR-08: Editing text bumps version, triggers reindex, keeps old chunks active & player 200."""
    _, admin_token = await _create_user(UserRole.ADMIN)
    _, student_token = await _create_user(UserRole.STUDENT)
    lesson, video, transcript = await _setup_lesson_with_transcript(with_chunk=True)
    assert transcript is not None

    payload = {
        "segments": [
            {"start": 0.0, "end": 4.5, "text": "Chào mừng các bạn đến với khóa học Python."},
            {"start": 4.5, "end": 9.0, "text": "Hôm nay chúng ta học về FastAPI nâng cao."},
        ]
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.put(
            f"/api/admin/transcripts/{transcript.id}",
            json=payload,
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert res.status_code == 200
        assert res.json() == {
            "message": "Transcript đã cập nhật.",
            "reindexing_triggered": True,
        }

        # Student player must remain 200 OK and serve updated subtitle text
        player_res = await ac.get(
            f"/api/lessons/{lesson.id}",
            headers={"Authorization": f"Bearer {student_token}"},
        )
        assert player_res.status_code == 200
        assert player_res.json()["transcript"] == payload["segments"]

    async with async_session_factory() as session:
        t_row = (
            await session.execute(select(Transcript).where(Transcript.id == transcript.id))
        ).scalar_one()
        assert t_row.version == 2

        v_row = (
            await session.execute(select(Video).where(Video.id == video.id))
        ).scalar_one()
        assert v_row.overall_status == VideoOverallStatus.COMPLETED

        index_step = (
            await session.execute(
                select(PipelineStepRecord).where(
                    PipelineStepRecord.video_id == video.id,
                    PipelineStepRecord.step == PipelineStep.INDEX,
                )
            )
        ).scalar_one()
        assert index_step.status == StepStatus.PENDING
        assert index_step.progress == 0.0

        active_chunks = (
            await session.execute(
                select(LessonChunk).where(
                    LessonChunk.lesson_id == lesson.id,
                    LessonChunk.is_active.is_(True),
                )
            )
        ).scalars().all()
        assert len(active_chunks) == 1
        assert active_chunks[0].transcript_version == 1

        # Claiming INDEX step via ReindexWorker preserves VideoOverallStatus.COMPLETED
        claimed = await ReindexWorker().claim_next_reindex_step(session, video_id=video.id)
        assert claimed is not None
        assert claimed.step == PipelineStep.INDEX
        assert claimed.status == StepStatus.PROCESSING
        await session.commit()

    async with async_session_factory() as session:
        v_after_claim = (
            await session.execute(select(Video).where(Video.id == video.id))
        ).scalar_one()
        assert v_after_claim.overall_status == VideoOverallStatus.COMPLETED
