"""End-to-End Verification & Staging Handover Smoke Script for E3 AI Q&A (E3.04).

Exercises all 4 Contract 08 §4 endpoints against real PostgreSQL + pgvector and real
Gemini Embedding / LLM providers:
  1. GET  /api/lessons/{lesson_id}/suggested-questions  (§4.3)
  2. POST /api/lessons/{lesson_id}/ask (in-scope)       (§4.1)
  3. POST /api/lessons/{lesson_id}/ask (out-of-scope)   (§4.1, BR-10)
  4. POST /api/lessons/{lesson_id}/ask (<5 chars -> 400 QUESTION_TOO_SHORT)
  5. GET  /api/lessons/{lesson_id}/chat-history         (§4.2)
  6. POST /api/ai-messages/{message_id}/feedback        (§4.4)

Usage:
  python scripts/test_e3_ai_qa_e2e.py [--base-url http://localhost:8000] [--lesson-id <UUID>]
  python scripts/test_e3_ai_qa_e2e.py --seed-sample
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
from app.modules.ai.service import AIIndexingService

SAMPLE_SEGMENTS = [
    (
        0.0,
        35.0,
        (
            "Chào mừng các bạn đến với bài học về FastAPI và bất đồng bộ trong Python. "
            "Hôm nay chúng ta tìm hiểu async def, await và cách event loop xử lý I/O không chặn."
        ),
    ),
    (
        35.0,
        75.0,
        (
            "Khi định nghĩa endpoint bằng async def trong FastAPI, coroutine sẽ nhường quyền điều "
            "khiển cho event loop mỗi khi gặp lệnh await như truy vấn PostgreSQL qua asyncpg "
            "hoặc gọi HTTP."
        ),
    ),
    (
        75.0,
        120.0,
        (
            "Lưu ý quan trọng là không được giữ transaction cơ sở dữ liệu mở trong lúc chờ API "
            "ngoài như S3 hoặc mô hình AI để tránh cạn kiệt connection pool."
        ),
    ),
]


async def _find_completed_indexed_lesson() -> tuple[UUID, str] | None:
    async with async_session_factory() as session:
        row = (
            await session.execute(
                text(
                    """
                    SELECT l.id, l.title
                    FROM lessons l
                    JOIN videos v ON v.lesson_id = l.id
                    JOIN lesson_chunks lc ON lc.lesson_id = l.id
                    JOIN chunk_embeddings ce ON ce.chunk_id = lc.id
                    WHERE v.overall_status = 'completed'
                      AND lc.is_active = true
                    GROUP BY l.id, l.title
                    ORDER BY COUNT(DISTINCT lc.id) DESC
                    LIMIT 1
                    """
                )
            )
        ).first()
        if row is None:
            return None
        return row.id, row.title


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
            full_name=f"E3 Smoke Student {suffix}",
            email=f"e3_smoke_{suffix}@example.com",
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


async def _seed_sample_indexed_lesson() -> tuple[UUID, UUID, str]:
    """Create a temporary published course + completed video + real Gemini-indexed chunks."""
    suffix = uuid4().hex[:6]
    async with async_session_factory() as session:
        cat = Category(id=uuid4(), name=f"E3 Smoke Cat {suffix}", slug=f"e3-smoke-{suffix}")
        course = Course(
            id=uuid4(),
            title=f"E3 Smoke Course {suffix}",
            category_id=cat.id,
            price=0,
            status=CourseStatus.PUBLISHED,
        )
        chapter = Chapter(id=uuid4(), course_id=course.id, title="Chương 1", order_index=0)
        lesson = Lesson(
            id=uuid4(),
            chapter_id=chapter.id,
            course_id=course.id,
            title="Bài 1: FastAPI Async & Kết nối DB an toàn",
            order_index=0,
            duration_seconds=120.0,
            is_trial_allowed=True,
        )
        video = Video(
            id=uuid4(),
            lesson_id=lesson.id,
            original_filename="e3_smoke.mp4",
            file_size_bytes=1024,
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

        for idx, (start_t, end_t, seg_text) in enumerate(SAMPLE_SEGMENTS):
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

    indexing_result = await AIIndexingService().index_lesson_transcript(lesson.id)
    print(
        f"[OK] Indexed sample lesson {lesson.id}: "
        f"{indexing_result.total_chunks} chunks, "
        f"{indexing_result.newly_embedded_chunks} embeddings ({indexing_result.embedding_version})"
    )
    return course.id, lesson.id, lesson.title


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
            lesson_title = f"lesson {lesson_id}"
        elif seed_sample:
            temp_course_id, target_lesson_id, lesson_title = await _seed_sample_indexed_lesson()
        else:
            found = await _find_completed_indexed_lesson()
            if found is None:
                raise RuntimeError(
                    "No completed indexed lesson found. Pass --lesson-id <UUID> or --seed-sample."
                )
            target_lesson_id, lesson_title = found

        temp_user_id, token = await _create_temp_student(target_lesson_id)
        headers = {"Authorization": f"Bearer {token}"}

        print(f"=== E3 AI Q&A E2E Verification (lesson={target_lesson_id}: {lesson_title}) ===")

        client_ctx = (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
            if base_url == "inprocess"
            else httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=70.0)
        )

        async with client_ctx as ac:
            # 1. Suggested questions (§4.3)
            sugg_res = await ac.get(
                f"/api/lessons/{target_lesson_id}/suggested-questions",
                headers=headers,
            )
            assert sugg_res.status_code == 200, sugg_res.text
            suggestions = sugg_res.json()["data"]
            assert 3 <= len(suggestions) <= 4
            print(f"[1/6] Suggested questions OK ({len(suggestions)} chips): {suggestions[0]}")

            # 2. Ask in-scope question (§4.1)
            in_scope_question = (
                "Vì sao không nên giữ transaction DB mở khi gọi API ngoài trong FastAPI?"
                if seed_sample
                else suggestions[0]
            )
            ask_res = await ac.post(
                f"/api/lessons/{target_lesson_id}/ask",
                headers=headers,
                json={"question": in_scope_question, "video_position_seconds": 80.0},
            )
            assert ask_res.status_code == 200, ask_res.text
            ask_body = ask_res.json()["data"]
            assert "X-AI-Questions-Remaining" in ask_res.headers
            assert "X-AI-Daily-Limit" in ask_res.headers
            ai_message_id = ask_body["id"]
            print(
                f"[2/6] Ask AI (in-scope) OK: out_of_scope={ask_body['is_out_of_scope']}, "
                f"sources={len(ask_body['sources'])}, latency={ask_body['processing_time']}s, "
                f"remaining={ask_body['questions_remaining']}/{ask_body['daily_limit']}"
            )

            # 3. Ask out-of-scope question (§4.1 / BR-10)
            oos_res = await ac.post(
                f"/api/lessons/{target_lesson_id}/ask",
                headers=headers,
                json={
                    "question": "Tỷ giá đô la Mỹ ngân hàng hôm nay là bao nhiêu?",
                    "video_position_seconds": 40.0,
                },
            )
            assert oos_res.status_code == 200, oos_res.text
            oos_body = oos_res.json()["data"]
            assert oos_body["is_out_of_scope"] is True
            assert oos_body["sources"] == []
            print(f"[3/6] Ask AI (out-of-scope) OK: answer={oos_body['answer'][:70]}...")

            # 4. Question too short -> 400 QUESTION_TOO_SHORT
            short_res = await ac.post(
                f"/api/lessons/{target_lesson_id}/ask",
                headers=headers,
                json={"question": "abc", "video_position_seconds": 10.0},
            )
            assert short_res.status_code == 400, short_res.text
            assert short_res.json()["error"]["code"] == "QUESTION_TOO_SHORT"
            print("[4/6] Validation 400 QUESTION_TOO_SHORT OK")

            # 5. Chat history (§4.2)
            hist_res = await ac.get(
                f"/api/lessons/{target_lesson_id}/chat-history",
                headers=headers,
            )
            assert hist_res.status_code == 200, hist_res.text
            hist_body = hist_res.json()
            assert hist_body["total"] >= 4
            print(f"[5/6] Chat history OK: total={hist_body['total']} messages")

            # 6. Feedback (§4.4)
            fb_res = await ac.post(
                f"/api/ai-messages/{ai_message_id}/feedback",
                headers=headers,
                json={"feedback": "up"},
            )
            assert fb_res.status_code == 200, fb_res.text
            assert fb_res.json()["feedback"] == "up"
            print(f"[6/6] AI feedback OK: {json.dumps(fb_res.json(), ensure_ascii=False)}")

        print("\n=== PASS: All E3.01–E3.03 endpoints verified end-to-end with real Gemini APIs ===")
    finally:
        if not keep_data:
            await _cleanup_entities(user_id=temp_user_id, course_id=temp_course_id)


def main() -> None:
    parser = argparse.ArgumentParser(description="E3 AI Q&A E2E Verification Script")
    parser.add_argument(
        "--base-url",
        default="inprocess",
        help="Target API base URL (e.g. http://localhost:8000) or 'inprocess'",
    )
    parser.add_argument("--lesson-id", type=UUID, default=None, help="Existing indexed lesson UUID")
    parser.add_argument(
        "--seed-sample",
        action="store_true",
        help="Seed a temporary completed lesson and index it with real Gemini embeddings",
    )
    parser.add_argument(
        "--keep-data",
        action="store_true",
        help="Do not delete temporary test user/course after verification",
    )
    args = parser.parse_args()
    asyncio.run(
        run_e2e(
            base_url=args.base_url,
            lesson_id=args.lesson_id,
            seed_sample=args.seed_sample,
            keep_data=args.keep_data,
        )
    )


if __name__ == "__main__":
    main()
