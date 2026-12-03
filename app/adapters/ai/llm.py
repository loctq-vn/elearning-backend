"""LLM provider adapter boundary with primary/fallback and key failover (Spec 10 §3.4, §8.4; Spec 11 §9.2)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.adapters.ai.gemini_keys import GeminiKeyPool
from app.core.config import Settings, settings

logger = logging.getLogger(__name__)

GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_LLM_CALL_TIMEOUT_SECONDS = 30.0
DEFAULT_LLM_TOTAL_TIMEOUT_SECONDS = 60.0
DEFAULT_LLM_TEMPERATURE = 0.2


class LLMError(RuntimeError):
    """Base error raised when an LLM generation request fails."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        is_timeout: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.is_timeout = is_timeout
        self.status_code = status_code


class LLMConfigurationError(LLMError):
    """Raised when LLM credentials or model configuration are invalid."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False, is_timeout=False)


class LLMTimeoutError(LLMError):
    """Raised when LLM generation exceeds the configured timeout budget."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=True, is_timeout=True, status_code=504)


class LLMProviderError(LLMError):
    """Raised when the upstream LLM provider returns an error or invalid payload."""


@dataclass(frozen=True, slots=True)
class LLMGenerateResult:
    """Result returned by an LLM provider for a single RAG generation request."""

    text: str
    model: str
    latency_ms: int
    used_fallback: bool = False


class LLMProvider(Protocol):
    """Protocol implemented by LLM adapters for dependency injection and testing."""

    async def generate_answer(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        primary_model: str | None = None,
        fallback_model: str | None = None,
    ) -> LLMGenerateResult:
        """Generate a grounded text response using primary model with optional fallback."""
        ...


def _parse_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(1.0, float(raw.strip()))
    except ValueError:
        return None


def _extract_gemini_text(payload: object) -> str:
    if not isinstance(payload, dict):
        raise LLMProviderError("Gemini LLM API returned non-object JSON.", retryable=True)

    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        prompt_feedback = payload.get("promptFeedback")
        if isinstance(prompt_feedback, dict) and prompt_feedback.get("blockReason"):
            raise LLMProviderError(
                f"Gemini blocked the prompt: {prompt_feedback.get('blockReason')}",
                retryable=False,
            )
        raise LLMProviderError("Gemini LLM API returned no candidates.", retryable=True)

    first = candidates[0]
    if not isinstance(first, dict):
        raise LLMProviderError("Gemini LLM API returned invalid candidate item.", retryable=True)

    content = first.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if isinstance(parts, list):
        texts = [
            str(part["text"])
            for part in parts
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        combined = "".join(texts).strip()
        if combined:
            return combined

    finish_reason = first.get("finishReason")
    if finish_reason in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT"}:
        raise LLMProviderError(
            f"Gemini stopped generation with reason={finish_reason}.",
            retryable=False,
        )
    raise LLMProviderError("Gemini LLM API returned empty text content.", retryable=True)


class GeminiLLMAdapter:
    """Google Gemini LLM adapter with multi-key failover and primary -> fallback policy."""

    def __init__(
        self,
        config: Settings = settings,
        *,
        api_keys: Sequence[str] | None = None,
        key_pool: GeminiKeyPool | None = None,
        base_url: str = GEMINI_API_BASE_URL,
        call_timeout_seconds: float = DEFAULT_LLM_CALL_TIMEOUT_SECONDS,
        total_timeout_seconds: float = DEFAULT_LLM_TOTAL_TIMEOUT_SECONDS,
        temperature: float = DEFAULT_LLM_TEMPERATURE,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.config = config
        if key_pool is not None:
            self.key_pool = key_pool
            self._model_pools: dict[str, GeminiKeyPool] | None = None
        else:
            keys = config.resolved_gemini_api_keys if api_keys is None else list(api_keys)
            self.key_pool = GeminiKeyPool(keys)
            self._model_pools = {}
        self.base_url = base_url.rstrip("/")
        self.call_timeout_seconds = max(1.0, float(call_timeout_seconds))
        self.total_timeout_seconds = max(
            self.call_timeout_seconds, float(total_timeout_seconds)
        )
        self.temperature = temperature
        self._client_factory = client_factory

    def _pool_for_model(self, model: str) -> GeminiKeyPool:
        if self._model_pools is None:
            return self.key_pool
        pool = self._model_pools.get(model)
        if pool is None:
            pool = GeminiKeyPool(self.key_pool.keys)
            self._model_pools[model] = pool
        return pool

    def _build_client(self, timeout_seconds: float) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds))

    async def generate_answer(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        primary_model: str | None = None,
        fallback_model: str | None = None,
    ) -> LLMGenerateResult:
        """Call primary model once (with key failover), falling back once on transient/timeout errors."""
        if not self.key_pool.has_keys:
            raise LLMConfigurationError(
                "No Gemini API keys configured (set GEMINI_API_KEY_1..3 or GEMINI_API_KEY)."
            )

        primary = (primary_model or self.config.ai_primary_model).removeprefix("models/").strip()
        fallback = (fallback_model or self.config.ai_fallback_model).removeprefix("models/").strip()
        if not primary:
            raise LLMConfigurationError("Primary LLM model must not be empty.")

        started_at = time.monotonic()
        deadline = started_at + self.total_timeout_seconds
        payload: dict[str, object] = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": self.temperature},
        }

        async with self._build_client(self.call_timeout_seconds) as client:
            try:
                text = await self._call_model_with_key_failover(
                    client,
                    model=primary,
                    payload=payload,
                    deadline=deadline,
                )
                return LLMGenerateResult(
                    text=text,
                    model=primary,
                    latency_ms=max(0, round((time.monotonic() - started_at) * 1000)),
                    used_fallback=False,
                )
            except LLMError as primary_exc:
                if not primary_exc.retryable:
                    raise

                remaining = deadline - time.monotonic()
                can_fallback = bool(fallback and fallback != primary and remaining > 0.25)
                if not can_fallback:
                    if remaining <= 0.25 and not primary_exc.is_timeout:
                        raise LLMTimeoutError(
                            f"LLM request exceeded total timeout budget ({self.total_timeout_seconds:.0f}s)."
                        ) from primary_exc
                    raise

                logger.warning(
                    "Primary LLM model=%s failed (%s); falling back to model=%s (remaining=%.1fs)",
                    primary,
                    primary_exc,
                    fallback,
                    remaining,
                )
                try:
                    text = await self._call_model_with_key_failover(
                        client,
                        model=fallback,
                        payload=payload,
                        deadline=deadline,
                        is_fallback=True,
                    )
                    return LLMGenerateResult(
                        text=text,
                        model=fallback,
                        latency_ms=max(0, round((time.monotonic() - started_at) * 1000)),
                        used_fallback=True,
                    )
                except LLMError as fallback_exc:
                    if primary_exc.is_timeout and fallback_exc.is_timeout:
                        raise LLMTimeoutError(
                            "Cả mô hình chính và dự phòng đều hết thời gian chờ."
                        ) from fallback_exc
                    raise

    async def _call_model_with_key_failover(
        self,
        client: httpx.AsyncClient,
        *,
        model: str,
        payload: dict[str, object],
        deadline: float,
        is_fallback: bool = False,
    ) -> str:
        pool = self._pool_for_model(model)
        candidate_keys = pool.get_candidate_keys()
        if not candidate_keys and is_fallback and pool.has_keys:
            # Shared external pool may have been cooled down by primary; fallback model gets one try.
            candidate_keys = list(pool.keys)
        if not candidate_keys:
            wait_s = pool.soonest_available_in()
            raise LLMProviderError(
                f"All Gemini API keys are currently rate-limited; retry in ~{wait_s:.0f}s.",
                retryable=True,
                status_code=429,
            )

        endpoint = f"{self.base_url}/models/{model}:generateContent"
        last_error: LLMError | None = None

        for api_key in candidate_keys:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise LLMTimeoutError(
                    f"LLM total timeout budget ({self.total_timeout_seconds:.0f}s) exceeded."
                )

            attempt_timeout = min(self.call_timeout_seconds, remaining)
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            }
            try:
                response = await client.post(
                    endpoint,
                    headers=headers,
                    json=payload,
                    timeout=attempt_timeout,
                )
            except httpx.TimeoutException as exc:
                logger.warning("Gemini LLM model=%s timed out after %.1fs", model, attempt_timeout)
                last_error = LLMTimeoutError(
                    f"Gemini LLM model={model} timed out after {attempt_timeout:.1f}s: {exc}"
                )
                continue
            except httpx.HTTPError as exc:
                logger.warning("Gemini LLM model=%s transport error: %s", model, exc)
                last_error = LLMProviderError(
                    f"Gemini LLM API transport error: {exc}",
                    retryable=True,
                    status_code=502,
                )
                continue

            if response.status_code < 400:
                return _extract_gemini_text(response.json())

            is_key_failover = response.status_code in {401, 403, 429, 503}
            if is_key_failover:
                default_cd = 300.0 if response.status_code in {401, 403} and "quota" not in response.text.lower() else None
                cooldown = pool.mark_rate_limited(
                    api_key,
                    retry_after_seconds=_parse_retry_after(response) or default_cd,
                )
                logger.warning(
                    "Gemini LLM key hit HTTP %d on model=%s; cooldown=%.0fs and failing over.",
                    response.status_code,
                    model,
                    cooldown,
                )
                last_error = LLMProviderError(
                    f"Gemini LLM API key/capacity error (HTTP {response.status_code}): "
                    f"{response.text[:300]}",
                    retryable=True,
                    status_code=response.status_code,
                )
                continue

            if response.status_code in {408, 504}:
                last_error = LLMTimeoutError(
                    f"Gemini LLM API returned timeout HTTP {response.status_code}: {response.text[:300]}"
                )
                continue

            retryable = response.status_code in {500, 502}
            err = LLMProviderError(
                f"Gemini LLM API returned HTTP {response.status_code}: {response.text[:300]}",
                retryable=retryable,
                status_code=response.status_code,
            )
            if not retryable:
                raise err
            last_error = err

        assert last_error is not None
        raise last_error


def create_llm_adapter(config: Settings = settings) -> LLMProvider:
    """Instantiate the configured Gemini LLM adapter."""
    return GeminiLLMAdapter(config=config)
