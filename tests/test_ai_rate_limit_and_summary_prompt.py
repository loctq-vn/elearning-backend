"""Unit tests for in-memory AI rate limiter, daily summary quota, and summary prompt helpers."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

import pytest

from app.adapters.ai.prompts import (
    MIN_SUMMARY_TRANSCRIPT_WORDS,
    build_summary_prompt,
    count_transcript_words,
    parse_summary_output,
)
from app.core.errors import AppError
from app.core.rate_limit import (
    DailyQuotaTracker,
    SlidingWindowRateLimiter,
    enforce_ai_rate_limit,
)


@dataclass(frozen=True)
class _Seg:
    text: str
    start_time: float
    end_time: float


def test_sliding_window_rate_limiter_enforces_limit_and_retry_after() -> None:
    now = 100.0
    limiter = SlidingWindowRateLimiter(time_fn=lambda: now)
    uid = uuid4()

    for _ in range(10):
        enforce_ai_rate_limit(user_id=uid, action="ai_ask", limit=10, window_seconds=60, limiter=limiter)

    with pytest.raises(AppError) as exc:
        enforce_ai_rate_limit(user_id=uid, action="ai_ask", limit=10, window_seconds=60, limiter=limiter)
    assert exc.value.status_code == 429
    assert exc.value.code == "RATE_LIMITED"
    assert exc.value.headers == {"Retry-After": "60"}

    # Advance 61s -> window expires and requests succeed again
    now = 161.0
    enforce_ai_rate_limit(user_id=uid, action="ai_ask", limit=10, window_seconds=60, limiter=limiter)


def test_daily_quota_tracker_counts_per_user_and_day() -> None:
    tracker = DailyQuotaTracker()
    uid = uuid4()
    assert tracker.get_used((uid, "2026-12-01")) == 0
    assert tracker.increment((uid, "2026-12-01")) == 1
    assert tracker.increment((uid, "2026-12-01")) == 2
    assert tracker.get_used((uid, "2026-12-02")) == 0


def test_summary_prompt_word_count_and_output_parsing() -> None:
    segs = [
        _Seg(text=" ".join(["đệ quy"] * 60), start_time=0.0, end_time=30.0),
        _Seg(text=" ".join(["base case"] * 50), start_time=30.0, end_time=75.0),
    ]
    assert count_transcript_words(segs) >= MIN_SUMMARY_TRANSCRIPT_WORDS

    bundle = build_summary_prompt(
        lesson_title="Bài 3: Đệ quy",
        scope="full",
        chapter_title=None,
        segments=segs,
    )
    assert "Bài 3: Đệ quy" in bundle.user_prompt
    assert "00:00" in bundle.user_prompt

    # Fenced JSON response parses cleanly
    parsed = parse_summary_output(
        '```json\n{"summary": "- Ý chính 1", "key_timestamps": [{"label": "Mở đầu", "start_time": 0, "end_time": 30}]}\n```',
        segments=segs,
    )
    assert parsed.summary == "- Ý chính 1"
    assert len(parsed.key_timestamps) == 1
    assert parsed.key_timestamps[0].label == "Mở đầu"

    # Plain markdown fallback derives key timestamps from segments
    fallback = parse_summary_output("- Ý chính markdown", segments=segs)
    assert fallback.summary == "- Ý chính markdown"
    assert len(fallback.key_timestamps) >= 1


def test_summary_prompt_uniformly_samples_very_long_transcripts() -> None:
    # Build > 90,000 chars of segments so sampling must preserve start and end.
    segs = [
        _Seg(
            text=f"Mục số {i:04d}: " + ("nội dung bài giảng dài " * 12),
            start_time=float(i * 10),
            end_time=float((i + 1) * 10),
        )
        for i in range(450)
    ]
    bundle = build_summary_prompt(
        lesson_title="Bài giảng dài 75 phút",
        scope="full",
        chapter_title=None,
        segments=segs,
    )
    assert "Mục số 0000:" in bundle.user_prompt
    assert "Mục số 0449:" in bundle.user_prompt
    assert len(bundle.user_prompt) <= 95_000


def test_build_suggested_questions_skips_greetings_and_grounds_in_chunks() -> None:
    from app.modules.ai.service import _build_suggested_questions

    chips = _build_suggested_questions(
        "Bài 1: Khái niệm cốt lõi",
        [
            "Hello, xin chào các bạn, chào mừng các bạn quay lại với kênh TI TV. Hôm nay chúng ta tìm hiểu về IS NULL trong SQL Server.",
            "Từ khóa IS NULL dùng để kiểm tra cột có giá trị rỗng hoặc chưa được nhập liệu hay không.",
            "Ngược lại IS NOT NULL giúp lọc các bản ghi đã có dữ liệu đầy đủ trong bảng.",
        ],
    )
    assert len(chips) == 4
    assert any("Khái niệm cốt lõi" in item for item in chips)
    assert all("xin chào" not in item.lower() and "quay lại với kênh" not in item.lower() for item in chips)
    assert any("IS NULL" in item for item in chips)

    empty_chips = _build_suggested_questions("Bài 2: Đệ quy trong Python", [])
    assert len(empty_chips) == 4
    assert any("Đệ quy trong Python" in item for item in empty_chips)


def test_summary_prompt_and_parser_validate_timestamps_against_duration() -> None:
    segs = [
        _Seg(text=" ".join(["nhập môn"] * 60), start_time=0.0, end_time=600.0),
        _Seg(text=" ".join(["thực hành"] * 60), start_time=600.0, end_time=1316.0),
    ]
    bundle = build_summary_prompt(
        lesson_title="Bài tập nhập môn",
        scope="full",
        chapter_title=None,
        segments=segs,
        max_duration_seconds=1316.0,
    )
    assert "21:56" in bundle.user_prompt
    assert "1316.0" in bundle.user_prompt

    # Drop timestamps starting past video duration (e.g. 33:16 = 1996s), clamp end_time, and sort ascending.
    parsed = parse_summary_output(
        (
            '{"summary": "- Ý 1\\n- Ý 2", "key_timestamps": ['
            '{"label": "Phần cuối", "start_time": 1200.0, "end_time": 1450.0}, '
            '{"label": "Mốc ảo vượt video", "start_time": 1996.0, "end_time": 2050.0}, '
            '{"label": "Mở đầu", "start_time": 10.0, "end_time": 120.0}'
            "]}"
        ),
        segments=segs,
        max_duration_seconds=1316.0,
    )
    assert [(ts.label, ts.start_time, ts.end_time) for ts in parsed.key_timestamps] == [
        ("Mở đầu", 10.0, 120.0),
        ("Phần cuối", 1200.0, 1316.0),
    ]

    # When every LLM timestamp exceeds video duration, fall back to valid transcript segments.
    all_invalid = parse_summary_output(
        (
            '{"summary": "- Ý chính", "key_timestamps": ['
            '{"label": "Quá dài", "start_time": 1996.0, "end_time": 2050.0}'
            "]}"
        ),
        segments=segs,
        max_duration_seconds=1316.0,
    )
    assert len(all_invalid.key_timestamps) == 2
    assert all(0.0 <= ts.start_time <= ts.end_time <= 1316.0 for ts in all_invalid.key_timestamps)
