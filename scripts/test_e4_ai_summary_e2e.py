"""End-to-End Verification & Handover Smoke Script for E4 AI Summary & AI Assistant (E4.01–E4.02).

Exercises Contract 08 §5.1 (and optionally §4 Q&A) against real PostgreSQL and real
Gemini LLM providers:
  1. POST /api/lessons/{lesson_id}/summarize (scope="full")         -> is_cached=false
  2. POST /api/lessons/{lesson_id}/summarize (repeat)               -> is_cached=true, quota unchanged
  3. POST /api/lessons/{lesson_id}/summarize (force_regenerate=true)-> is_cached=false, quota -1
  4. POST /api/lessons/{lesson_id}/summarize (scope="chapter")      -> is_cached=false, quota -1
  5. POST /api/lessons/{lesson_id}/summarize (missing chapter_id)   -> 400 VALIDATION_ERROR

Usage:
  python scripts/test_e4_ai_summary_e2e.py --seed-sample
  python scripts/test_e4_ai_summary_e2e.py --base-url https://your-staging-host --lesson-id <UUID>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID, uuid4

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from sqlalchemy import delete, select, text

from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.db.models.schema import (
    Category,
    Chapter,
    Course,
    CourseStatus,
    Enrollment,
    Lesson,
    Transcript,
    TranscriptSegment,
    User,
    UserRole,
    Video,
    VideoOverallStatus,
)
from app.db.session import async_session_factory
from app.main import app

SAMPLE_SUMMARY_SEGMENTS = [
    (
        0.0,
        35.0,
        (
            "Chào mừng các bạn đến với bài giảng về kiến trúc Backend FastAPI và xử lý bất đồng bộ trong Python. "
            "Trong phần mở đầu, chúng ta tìm hiểu sự khác biệt giữa xử lý đồng bộ truyền thống và mô hình event loop "
            "khi phục vụ hàng nghìn kết nối đồng thời trên Amazon EC2."
        ),
    ),
    (
        35.0,
        75.0,
        (
            "Khi sử dụng async def và await với SQLAlchemy AsyncSession cùng driver asyncpg, mỗi coroutine sẽ nhường quyền "
            "điều khiển cho event loop trong thời gian chờ truy vấn PostgreSQL trên Amazon RDS hoặc chờ phản hồi từ Amazon S3."
        ),
    ),
    (
        75.0,
        120.0,
        (
            "Một nguyên tắc sống còn là tuyệt đối không giữ transaction cơ sở dữ liệu mở trong lúc gọi mô hình trí tuệ nhân tạo "
            "như Gemini LLM hoặc API thanh toán bên ngoài, vì mỗi lần chờ có thể kéo dài hàng chục giây và làm cạn connection pool."
        ),
    ),
    (
        120.0,
        165.0,
        (
            "Thay vào đó, hệ thống tách thành ba pha rõ ràng: đọc kiểm tra quyền và hạn mức trong một phiên DB ngắn, "
            "gọi dịch vụ AI hoàn toàn bên ngoài transaction, rồi mở phiên DB ngắn thứ hai để lưu cache theo phiên bản transcript "
            "và ghi nhận nhật ký sử dụng bền vững."
        ),
    ),
]


async def _find_completed_summarizable_lesson() -> tuple[UUID, UUID, str] | None:
    async with async_session_factory() as session:
        row = (
            await session.execute(
                text(
                    r"""
                    SELECT l.id, l.chapter_id, l.title
                    FROM lessons l
                    JOIN videos v ON v.lesson_id = l.id
                    JOIN transcripts t ON t.lesson_id = l.id
                    JOIN transcript_segments ts ON ts.transcript_id = t.id
                    WHERE v.overall_status = 'completed'
                    GROUP BY l.id, l.chapter_id, l.title
                    HAVING SUM(array_length(regexp_split_to_array(trim(ts.text), '\s+'), 1)) >= 100
                    ORDER BY COUNT(ts.id) DESC
                    LIMIT 1
                    """
                )
            )
        ).first()
        if row is None:
            return None
        return row.id, row.chapter_id, row.title


async def _get_lesson_chapter(lesson_id: UUID) -> tuple[UUID, str]:
    async with async_session_factory() as session:
        lesson = (
            await session.execute(select(Lesson).where(Lesson.id == lesson_id))
        ).scalar_one_or_none()
        if lesson is None:
            raise RuntimeError(f"Lesson {lesson_id} does not exist")
        return lesson.chapter_id, lesson.title


async def _create_temp_student(lesson_id: UUID) -> tuple[UUID, str]:
    suffix = uuid4().hex[:8]
    async with async_session_factory() as session:
        lesson = (
            await session.execute(select(Lesson).where(Lesson.id == lesson_id))
        ).scalar_one_or_none()
        if lesson is None:
            raise RuntimeError(f"Lesson {lesson_id} does not exist")

        student = User(
            id=uuid4(),
            full_name=f"E4 Smoke Student {suffix}",
            email=f"e4_smoke_{suffix}@example.com",
            password_hash=get_password_hash("Password@123"),
            role=UserRole.STUDENT,
            is_verified=True,
            is_locked=False,
        )
        session.add(student)
        await session.flush()

        session.add(
            Enrollment(
                id=uuid4(),
                user_id=student.id,
                course_id=lesson.course_id,
                source="paid",
            )
        )
        await session.commit()
        return student.id, create_access_token(student.id)


async def _seed_sample_lesson() -> tuple[UUID, UUID, UUID, str]:
    suffix = uuid4().hex[:6]
    async with async_session_factory() as session:
        cat = Category(id=uuid4(), name=f"E4 Smoke Cat {suffix}", slug=f"e4-smoke-{suffix}")
        course = Course(
            id=uuid4(),
            title=f"E4 Smoke Course {suffix}",
            category_id=cat.id,
            price=0,
            status=CourseStatus.PUBLISHED,
        )
        chapter = Chapter(id=uuid4(), course_id=course.id, title="Chương 1: FastAPI Async", order_index=0)
        lesson = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài 1: Tách Transaction khi gọi AI Service",
            order_index=0,
            duration_seconds=165.0,
            is_trial_allowed=True,
        )
        video = Video(
            id=uuid4(),
            lesson_id=lesson.id,
            original_filename="e4_smoke.mp4",
            file_size_bytes=2048,
            mime_type="video/mp4",
            overall_status=VideoOverallStatus.COMPLETED,
        )
        transcript = Transcript(
            id=uuid4(),
            lesson_id=lesson.id,
            video_id=video.id,
            language="vi",
            version=1,
        )
        session.add(cat)
        await session.flush()
        session.add(course)
        await session.flush()
        session.add(chapter)
        await session.flush()
        session.add(lesson)
        await session.flush()
        session.add(video)
        await session.flush()
        session.add(transcript)
        await session.flush()

        for idx, (start_t, end_t, seg_text) in enumerate(SAMPLE_SUMMARY_SEGMENTS):
            session.add(
                TranscriptSegment(
                    id=uuid4(),
                    transcript_id=transcript.id,
                    segment_index=idx,
                    start_time=start_t,
                    end_time=end_t,
                    text=seg_text,
                )
            )
        await session.commit()
        return course.id, chapter.id, lesson.id, lesson.title


async def _cleanup_entities(*, user_id: UUID | None, course_id: UUID | None) -> None:
    async with async_session_factory() as session:
        if user_id is not None:
            await session.execute(delete(User).where(User.id == user_id))
        if course_id is not None:
            await session.execute(delete(Course).where(Course.id == course_id))
        await session.commit()


async def run_e2e(*, base_url: str, lesson_id: UUID | None, seed_sample: bool, keep_data: bool) -> None:
    if not settings.resolved_gemini_api_keys:
        raise RuntimeError("No GEMINI_API_KEY configured in environment/.env.")

    temp_course_id: UUID | None = None
    temp_user_id: UUID | None = None

    try:
        if lesson_id is not None:
            target_lesson_id = lesson_id
            target_chapter_id, lesson_title = await _get_lesson_chapter(lesson_id)
        elif seed_sample:
            temp_course_id, target_chapter_id, target_lesson_id, lesson_title = await _seed_sample_lesson()
        else:
            found = await _find_completed_summarizable_lesson()
            if found is None:
                raise RuntimeError(
                    "No completed lesson with >=100 transcript words found. Pass --lesson-id <UUID> or --seed-sample."
                )
            target_lesson_id, target_chapter_id, lesson_title = found

        temp_user_id, token = await _create_temp_student(target_lesson_id)
        headers = {"Authorization": f"Bearer {token}"}

        print(f"=== E4 AI Summary E2E Verification (lesson={target_lesson_id}: {lesson_title}) ===")

        client_ctx = (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
            if base_url == "inprocess"
            else httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=70.0)
        )

        async with client_ctx as ac:
            # 1. Full summary (fresh or existing cache if real lesson)
            res1 = await ac.post(
                f"/api/lessons/{target_lesson_id}/summarize",
                headers=headers,
                json={"scope": "full"},
            )
            assert res1.status_code == 200, res1.text
            data1 = res1.json()["data"]
            assert "X-AI-Summary-Remaining" in res1.headers
            assert "X-AI-Summary-Daily-Limit" in res1.headers
            assert len(data1["summary"]) > 0
            assert len(data1["key_timestamps"]) >= 1
            print(
                f"[1/5] Full summary OK: is_cached={data1['is_cached']}, "
                f"timestamps={len(data1['key_timestamps'])}, "
                f"remaining={data1['summaries_remaining']}/{data1['daily_limit']}"
            )

            # 2. Repeat call -> guaranteed cache hit & quota unchanged
            res2 = await ac.post(
                f"/api/lessons/{target_lesson_id}/summarize",
                headers=headers,
                json={"scope": "full"},
            )
            assert res2.status_code == 200, res2.text
            data2 = res2.json()["data"]
            assert data2["is_cached"] is True
            assert data2["summaries_remaining"] == data1["summaries_remaining"]
            print(
                f"[2/5] Cache hit OK: is_cached=True, remaining={data2['summaries_remaining']} (unchanged)"
            )

            # 3. Force regenerate -> bypasses cache and deducts 1 quota
            res3 = await ac.post(
                f"/api/lessons/{target_lesson_id}/summarize",
                headers=headers,
                json={"scope": "full", "force_regenerate": True},
            )
            assert res3.status_code == 200, res3.text
            data3 = res3.json()["data"]
            assert data3["is_cached"] is False
            assert data3["summaries_remaining"] == data2["summaries_remaining"] - 1
            print(
                f"[3/5] Force regenerate OK: is_cached=False, remaining={data3['summaries_remaining']}"
            )

            # 4. Chapter summary -> scope="chapter"
            res4 = await ac.post(
                f"/api/lessons/{target_lesson_id}/summarize",
                headers=headers,
                json={"scope": "chapter", "chapter_id": str(target_chapter_id), "force_regenerate": True},
            )
            assert res4.status_code == 200, res4.text
            data4 = res4.json()["data"]
            assert data4["is_cached"] is False
            assert data4["summaries_remaining"] == data3["summaries_remaining"] - 1
            print(
                f"[4/5] Chapter summary OK: timestamps={len(data4['key_timestamps'])}, "
                f"remaining={data4['summaries_remaining']}"
            )

            # 5. Missing chapter_id when scope="chapter" -> 400 VALIDATION_ERROR
            res5 = await ac.post(
                f"/api/lessons/{target_lesson_id}/summarize",
                headers=headers,
                json={"scope": "chapter"},
            )
            assert res5.status_code == 400, res5.text
            assert res5.json()["error"]["code"] == "VALIDATION_ERROR"
            print("[5/5] Missing chapter_id validation OK: 400 VALIDATION_ERROR")

            print("\nSample JSON summary payload (Contract 08 §5.1):")
            print(json.dumps({"data": data4, "message": "OK"}, ensure_ascii=False, indent=2)[:700])
            print("\n[PASS] All E4.01-E4.02 Summary E2E checks passed!")
    finally:
        if not keep_data:
            await _cleanup_entities(user_id=temp_user_id, course_id=temp_course_id)


def main() -> None:
    parser = argparse.ArgumentParser(description="E4.01-E4.02 AI Summary E2E verification")
    parser.add_argument(
        "--base-url",
        default="inprocess",
        help="Target API base URL (e.g. http://localhost:8000) or 'inprocess' (default)",
    )
    parser.add_argument("--lesson-id", default=None, help="Existing completed lesson UUID")
    parser.add_argument(
        "--seed-sample",
        action="store_true",
        help="Seed a temporary lesson with >=100 transcript words, verify, and clean up",
    )
    parser.add_argument(
        "--keep-data",
        action="store_true",
        help="Keep temporary seeded data after completion",
    )
    args = parser.parse_args()
    lesson_uuid = UUID(args.lesson_id) if args.lesson_id else None
    asyncio.run(
        run_e2e(
            base_url=args.base_url,
            lesson_id=lesson_uuid,
            seed_sample=args.seed_sample,
            keep_data=args.keep_data,
        )
    )


if __name__ == "__main__":
    main()
