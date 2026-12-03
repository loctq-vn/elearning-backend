"""Unit tests for E2.01 RAG prompts and E2.02 Gemini LLM adapter (Spec 10 §3.4, §8.4; Spec 11 §9)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from app.adapters.ai.gemini_keys import GeminiKeyPool
from app.adapters.ai.llm import (
    GeminiLLMAdapter,
    LLMConfigurationError,
    LLMProviderError,
    LLMTimeoutError,
    create_llm_adapter,
)
from app.adapters.ai.prompts import (
    OUT_OF_SCOPE_SENTINEL,
    QA_PROMPT_VERSION,
    ChatHistoryTurn,
    build_rag_prompt,
    parse_rag_answer,
)
from app.core.config import Settings


@dataclass(slots=True)
class _DummySource:
    text: str
    start_time: float | None
    end_time: float | None


def _isolated_settings(**kwargs: Any) -> Settings:
    return Settings(_env_file=None, **kwargs)  # type: ignore[call-arg]


def test_rag_prompt_builder_formats_context_timestamps_and_history() -> None:
    """E2.01: Verify prompt includes version, scope rules, chunk timestamps, and history."""
    assert 1 <= len(QA_PROMPT_VERSION) <= 20

    sources = [
        _DummySource(
            text="Đệ quy là kỹ thuật một hàm tự gọi lại chính nó.",
            start_time=65.0,
            end_time=95.0,
        ),
        _DummySource(
            text="Mỗi hàm đệ quy cần có điều kiện dừng (base case).",
            start_time=3665.0,
            end_time=3700.0,
        ),
    ]
    history = [
        ChatHistoryTurn(
            question=f"Câu hỏi trước {i}",
            answer=f"Trả lời trước {i}",
        )
        for i in range(7)
    ]

    bundle = build_rag_prompt(
        question="Base case dùng để làm gì?",
        sources=sources,
        lesson_title="Bài 3: Đệ quy",
        video_position_seconds=70.0,
        chat_history=history,
    )

    assert bundle.version == QA_PROMPT_VERSION
    assert "<transcript_context>" in bundle.system_prompt
    assert OUT_OF_SCOPE_SENTINEL in bundle.system_prompt
    assert "Bài 3: Đệ quy" in bundle.user_prompt
    assert "[Nguồn 1 | 01:05 - 01:35]" in bundle.user_prompt
    assert "[Nguồn 2 | 01:01:05 - 01:01:40]" in bundle.user_prompt
    assert "Base case dùng để làm gì?" in bundle.user_prompt
    # History is bounded to the most recent 5 turns
    assert "Câu hỏi trước 0" not in bundle.user_prompt
    assert "Câu hỏi trước 1" not in bundle.user_prompt
    assert "Câu hỏi trước 2" in bundle.user_prompt
    assert "Câu hỏi trước 6" in bundle.user_prompt

    with pytest.raises(ValueError):
        build_rag_prompt(question="test", sources=[])


def test_parse_rag_answer_detects_out_of_scope_sentinel() -> None:
    """E2.01/E2.04: Sentinel prefix triggers out-of-scope flag and strips internal marker."""
    in_scope = parse_rag_answer("Đệ quy cần điều kiện dừng [01:05].", video_position_seconds=65.0)
    assert in_scope.is_out_of_scope is False
    assert in_scope.answer == "Đệ quy cần điều kiện dừng [01:05]."

    flagged = parse_rag_answer(
        "[OUT_OF_SCOPE] Bài giảng không đề cập tới nội dung này.",
        video_position_seconds=65.0,
    )
    assert flagged.is_out_of_scope is True
    assert flagged.answer == "Bài giảng không đề cập tới nội dung này."

    empty_flagged = parse_rag_answer("[out_of_scope]", video_position_seconds=125.0)
    assert empty_flagged.is_out_of_scope is True
    assert "02:05" in empty_flagged.answer


@pytest.mark.asyncio
async def test_llm_adapter_primary_success_and_key_failover() -> None:
    """E2.02: Primary succeeds without fallback; 429 on key-1 fails over to key-2."""
    calls: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key", "")
        body = json.loads(request.content.decode("utf-8"))
        calls.append((request.url.path, key, body))
        if key == "key-1":
            return httpx.Response(429, headers={"Retry-After": "10"}, text="rate limited")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": "Câu trả lời chuẩn xác [01:05]."}]},
                        "finishReason": "STOP",
                    }
                ]
            },
        )

    cfg = _isolated_settings(
        ai_primary_model="gemini-3.5-flash-lite",
        ai_fallback_model="gemini-3.5-flash",
        gemini_api_key_1="key-1",
        gemini_api_key_2="key-2",
    )
    assert isinstance(create_llm_adapter(cfg), GeminiLLMAdapter)

    adapter = GeminiLLMAdapter(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    res = await adapter.generate_answer(
        system_prompt="system",
        user_prompt="user",
    )

    assert res.text == "Câu trả lời chuẩn xác [01:05]."
    assert res.model == "gemini-3.5-flash-lite"
    assert res.used_fallback is False
    assert [c[1] for c in calls] == ["key-1", "key-2"]
    assert all("/models/gemini-3.5-flash-lite:generateContent" in c[0] for c in calls)
    assert calls[1][2]["system_instruction"]["parts"][0]["text"] == "system"  # type: ignore[index]


@pytest.mark.asyncio
async def test_llm_adapter_fallback_on_429_and_timeout() -> None:
    """E2.02: Primary hitting 429/timeout on all keys triggers fallback model once."""
    paths_called: list[str] = []

    def rate_limit_handler(request: httpx.Request) -> httpx.Response:
        paths_called.append(request.url.path)
        if "gemini-3.5-flash-lite" in request.url.path:
            return httpx.Response(503, text="overloaded")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": "Trả lời từ model dự phòng."}]}, "finishReason": "STOP"}
                ]
            },
        )

    cfg = _isolated_settings(
        ai_primary_model="gemini-3.5-flash-lite",
        ai_fallback_model="gemini-3.5-flash",
        gemini_api_key_1="key-1",
    )
    adapter = GeminiLLMAdapter(
        config=cfg,
        key_pool=GeminiKeyPool(["key-1"]),
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(rate_limit_handler)),
    )
    res = await adapter.generate_answer(system_prompt="sys", user_prompt="usr")
    assert res.used_fallback is True
    assert res.model == "gemini-3.5-flash"
    assert res.text == "Trả lời từ model dự phòng."
    assert len(paths_called) == 2
    assert "gemini-3.5-flash-lite" in paths_called[0]
    assert "gemini-3.5-flash:" in paths_called[1]

    # Timeout on primary -> fallback succeeds
    timeout_paths: list[str] = []

    def timeout_then_ok(request: httpx.Request) -> httpx.Response:
        timeout_paths.append(request.url.path)
        if "gemini-3.5-flash-lite" in request.url.path:
            raise httpx.ReadTimeout("primary read timeout", request=request)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": "Fallback sau timeout."}]}, "finishReason": "STOP"}
                ]
            },
        )

    timeout_adapter = GeminiLLMAdapter(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(timeout_then_ok)),
    )
    timeout_res = await timeout_adapter.generate_answer(system_prompt="sys", user_prompt="usr")
    assert timeout_res.used_fallback is True
    assert timeout_res.model == "gemini-3.5-flash"
    assert len(timeout_paths) == 2


@pytest.mark.asyncio
async def test_llm_adapter_both_fail_raises_typed_errors() -> None:
    """E2.02: Both models failing raises LLMTimeoutError or LLMProviderError; missing keys fails fast."""
    cfg = _isolated_settings(
        ai_primary_model="gemini-3.5-flash-lite",
        ai_fallback_model="gemini-3.5-flash",
        gemini_api_key_1="key-1",
    )

    def all_timeout(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    timeout_adapter = GeminiLLMAdapter(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(all_timeout)),
    )
    with pytest.raises(LLMTimeoutError):
        await timeout_adapter.generate_answer(system_prompt="s", user_prompt="u")

    def all_503(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    provider_adapter = GeminiLLMAdapter(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(all_503)),
    )
    with pytest.raises(LLMProviderError) as prov_exc:
        await provider_adapter.generate_answer(system_prompt="s", user_prompt="u")
    assert prov_exc.value.status_code == 503

    # Non-retryable 400 does NOT trigger fallback
    called: list[str] = []

    def bad_request(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        return httpx.Response(400, text="bad payload")

    bad_req_adapter = GeminiLLMAdapter(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(bad_request)),
    )
    with pytest.raises(LLMProviderError) as bad_exc:
        await bad_req_adapter.generate_answer(system_prompt="s", user_prompt="u")
    assert bad_exc.value.retryable is False
    assert len(called) == 1

    # Missing API keys
    empty_adapter = GeminiLLMAdapter(config=_isolated_settings(), api_keys=[])
    with pytest.raises(LLMConfigurationError) as cfg_exc:
        await empty_adapter.generate_answer(system_prompt="s", user_prompt="u")
    assert cfg_exc.value.retryable is False


@pytest.mark.asyncio
async def test_llm_adapter_fails_over_on_403_permission_denied() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key", "")
        calls.append(key)
        if key == "key-unbilled":
            return httpx.Response(403, text='{"error":{"status":"PERMISSION_DENIED"}}')
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "OK"}]}, "finishReason": "STOP"}]},
        )

    cfg = _isolated_settings(
        gemini_api_key_1="key-unbilled",
        gemini_api_key_2="key-valid",
    )
    adapter = GeminiLLMAdapter(
        config=cfg,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    res = await adapter.generate_answer(system_prompt="s", user_prompt="u")
    assert res.text == "OK"
    assert calls == ["key-unbilled", "key-valid"]
