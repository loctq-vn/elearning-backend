"""Embedding provider adapter boundary (Spec 10 §3.4, §8.4, Spec 11 §7.1)."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

import httpx

from app.adapters.ai.gemini_keys import GeminiKeyPool
from app.core.config import Settings, settings

logger = logging.getLogger(__name__)

OPENAI_EMBEDDINGS_URL = "https://api.openai.com/v1/embeddings"
GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_EMBEDDING_TIMEOUT_SECONDS = 30.0
DEFAULT_EMBEDDING_BATCH_SIZE = 64


class EmbeddingError(RuntimeError):
    """Base error raised when generating text embeddings fails."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class EmbeddingConfigurationError(EmbeddingError):
    """Raised when embedding provider credentials or dimensions are misconfigured."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class EmbeddingProvider(Protocol):
    """Protocol implemented by embedding adapters for dependency injection and testing."""

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[list[float]]:
        """Generate embedding vectors for a sequence of document texts."""
        ...

    async def embed_query(
        self,
        text: str,
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[float]:
        """Generate an embedding vector for a single search query."""
        ...


def _l2_normalize(vector: list[float]) -> list[float]:
    """Normalize a vector to unit L2 norm when non-zero and not already unit-length."""
    norm = math.sqrt(sum(x * x for x in vector))
    if norm <= 0.0 or abs(norm - 1.0) <= 1e-4:
        return vector
    return [x / norm for x in vector]


def _parse_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(1.0, float(raw.strip()))
    except ValueError:
        return None


class GeminiEmbeddingAdapter:
    """Google Gemini embeddings adapter with multi-key failover and MRL support."""

    def __init__(
        self,
        config: Settings = settings,
        *,
        api_keys: Sequence[str] | None = None,
        key_pool: GeminiKeyPool | None = None,
        base_url: str = GEMINI_API_BASE_URL,
        timeout_seconds: float = DEFAULT_EMBEDDING_TIMEOUT_SECONDS,
        batch_size: int = DEFAULT_EMBEDDING_BATCH_SIZE,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.config = config
        if key_pool is not None:
            self.key_pool = key_pool
        else:
            keys = config.resolved_gemini_api_keys if api_keys is None else list(api_keys)
            self.key_pool = GeminiKeyPool(keys)
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.batch_size = max(1, min(100, batch_size))
        self._client_factory = client_factory

    def _build_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds))

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[list[float]]:
        """Generate ``RETRIEVAL_DOCUMENT`` embeddings in batches via ``batchEmbedContents``."""
        if not texts:
            return []

        cleaned_texts = [t.strip() for t in texts]
        if any(not t for t in cleaned_texts):
            raise EmbeddingConfigurationError("Cannot generate embeddings for empty text.")

        if not self.key_pool.has_keys:
            raise EmbeddingConfigurationError(
                "No Gemini API keys configured (set GEMINI_API_KEY_1..3 or GEMINI_API_KEY)."
            )

        target_model = (model or self.config.embedding_model).removeprefix("models/")
        target_dim = dimensions or self.config.embedding_dim
        if target_dim <= 0:
            raise EmbeddingConfigurationError(f"Invalid embedding dimension: {target_dim}")

        endpoint = f"{self.base_url}/models/{target_model}:batchEmbedContents"
        all_vectors: list[list[float]] = []

        async with self._build_client() as client:
            for start in range(0, len(cleaned_texts), self.batch_size):
                batch = cleaned_texts[start : start + self.batch_size]
                payload = {
                    "requests": [
                        {
                            "model": f"models/{target_model}",
                            "content": {"parts": [{"text": text}]},
                            "taskType": "RETRIEVAL_DOCUMENT",
                            "outputDimensionality": target_dim,
                        }
                        for text in batch
                    ]
                }
                body = await self._post_with_key_failover(client, endpoint, payload)
                raw_embeddings = body.get("embeddings")
                if not isinstance(raw_embeddings, list) or len(raw_embeddings) != len(batch):
                    raise EmbeddingError(
                        "Gemini Embedding API returned an unexpected payload size.",
                        retryable=True,
                    )

                for item in raw_embeddings:
                    vec = item.get("values") if isinstance(item, dict) else None
                    all_vectors.append(self._validate_and_normalize(vec, target_dim))

        return all_vectors

    async def embed_query(
        self,
        text: str,
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[float]:
        """Generate a ``RETRIEVAL_QUERY`` embedding via ``embedContent``."""
        cleaned = text.strip()
        if not cleaned:
            raise EmbeddingConfigurationError("Cannot generate embedding for empty query.")

        if not self.key_pool.has_keys:
            raise EmbeddingConfigurationError(
                "No Gemini API keys configured (set GEMINI_API_KEY_1..3 or GEMINI_API_KEY)."
            )

        target_model = (model or self.config.embedding_model).removeprefix("models/")
        target_dim = dimensions or self.config.embedding_dim
        if target_dim <= 0:
            raise EmbeddingConfigurationError(f"Invalid embedding dimension: {target_dim}")

        endpoint = f"{self.base_url}/models/{target_model}:embedContent"
        payload = {
            "model": f"models/{target_model}",
            "content": {"parts": [{"text": cleaned}]},
            "taskType": "RETRIEVAL_QUERY",
            "outputDimensionality": target_dim,
        }
        async with self._build_client() as client:
            body = await self._post_with_key_failover(client, endpoint, payload)

        embedding_obj = body.get("embedding")
        vec = embedding_obj.get("values") if isinstance(embedding_obj, dict) else None
        return self._validate_and_normalize(vec, target_dim)

    async def _post_with_key_failover(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        payload: Mapping[str, object],
    ) -> dict[str, object]:
        candidate_keys = self.key_pool.get_candidate_keys()
        if not candidate_keys:
            wait_s = self.key_pool.soonest_available_in()
            raise EmbeddingError(
                f"All Gemini API keys are currently rate-limited; retry in ~{wait_s:.0f}s.",
                retryable=True,
            )

        last_error: EmbeddingError | None = None
        for api_key in candidate_keys:
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            }
            try:
                response = await client.post(endpoint, headers=headers, json=payload)
            except httpx.TimeoutException as exc:
                last_error = EmbeddingError(
                    f"Gemini Embedding API timed out after {self.timeout_seconds}s: {exc}",
                    retryable=True,
                )
                continue
            except httpx.HTTPError as exc:
                last_error = EmbeddingError(
                    f"Gemini Embedding API transport error: {exc}",
                    retryable=True,
                )
                continue

            if response.status_code < 400:
                data = response.json()
                if isinstance(data, dict):
                    return data
                raise EmbeddingError("Gemini Embedding API returned non-object JSON.", retryable=True)

            is_key_failover = response.status_code in {401, 403, 429, 503}
            if is_key_failover:
                default_cd = 300.0 if response.status_code in {401, 403} and "quota" not in response.text.lower() else None
                cooldown = self.key_pool.mark_rate_limited(
                    api_key,
                    retry_after_seconds=_parse_retry_after(response) or default_cd,
                )
                logger.warning(
                    "Gemini key hit HTTP %d; placed in cooldown for %.0fs and failing over.",
                    response.status_code,
                    cooldown,
                )
                last_error = EmbeddingError(
                    f"Gemini Embedding API key/capacity error (HTTP {response.status_code}): "
                    f"{response.text[:300]}",
                    retryable=True,
                )
                continue

            retryable = response.status_code in {408, 500, 502, 504}
            err = EmbeddingError(
                f"Gemini Embedding API returned HTTP {response.status_code}: {response.text[:300]}",
                retryable=retryable,
            )
            if not retryable:
                raise err
            last_error = err

        assert last_error is not None
        raise last_error

    @staticmethod
    def _validate_and_normalize(vec: object, target_dim: int) -> list[float]:
        if not isinstance(vec, list) or len(vec) != target_dim:
            actual = len(vec) if isinstance(vec, list) else type(vec).__name__
            raise EmbeddingError(
                f"Embedding vector dimension mismatch: expected {target_dim}, got {actual}",
                retryable=False,
            )
        return _l2_normalize([float(v) for v in vec])


class OpenAIEmbeddingAdapter:
    """OpenAI embeddings client implementing the AI Adapter boundary (Spec 10 §8.4)."""

    def __init__(
        self,
        config: Settings = settings,
        *,
        api_key: str | None = None,
        base_url: str = OPENAI_EMBEDDINGS_URL,
        timeout_seconds: float = DEFAULT_EMBEDDING_TIMEOUT_SECONDS,
        batch_size: int = DEFAULT_EMBEDDING_BATCH_SIZE,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.config = config
        self.api_key = config.openai_api_key if api_key is None else api_key
        self.base_url = base_url
        self.timeout_seconds = timeout_seconds
        self.batch_size = max(1, batch_size)
        self._client_factory = client_factory

    def _build_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds))

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[list[float]]:
        """Generate embeddings for ``texts`` in batches using OpenAI API."""
        if not texts:
            return []

        cleaned_texts = [t.strip() for t in texts]
        if any(not t for t in cleaned_texts):
            raise EmbeddingConfigurationError("Cannot generate embeddings for empty text.")

        if not self.api_key:
            raise EmbeddingConfigurationError(
                "OPENAI_API_KEY is not configured for embedding generation."
            )

        target_model = model or self.config.embedding_model
        target_dim = dimensions or self.config.embedding_dim
        if target_dim <= 0:
            raise EmbeddingConfigurationError(f"Invalid embedding dimension: {target_dim}")

        all_vectors: list[list[float]] = []
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        async with self._build_client() as client:
            for start in range(0, len(cleaned_texts), self.batch_size):
                batch = cleaned_texts[start : start + self.batch_size]
                payload: dict[str, object] = {
                    "model": target_model,
                    "input": batch,
                }
                if target_model.startswith("text-embedding-3-"):
                    payload["dimensions"] = target_dim

                try:
                    response = await client.post(
                        self.base_url,
                        headers=headers,
                        json=payload,
                    )
                except httpx.TimeoutException as exc:
                    raise EmbeddingError(
                        f"Embedding API timed out after {self.timeout_seconds}s: {exc}",
                        retryable=True,
                    ) from exc
                except httpx.HTTPError as exc:
                    raise EmbeddingError(
                        f"Embedding API transport error: {exc}",
                        retryable=True,
                    ) from exc

                if response.status_code >= 400:
                    retryable = response.status_code in {408, 429, 500, 502, 503, 504}
                    raise EmbeddingError(
                        f"Embedding API returned HTTP {response.status_code}: {response.text[:300]}",
                        retryable=retryable,
                    )

                body = response.json()
                raw_data = body.get("data")
                if not isinstance(raw_data, list) or len(raw_data) != len(batch):
                    raise EmbeddingError(
                        "Embedding API returned an unexpected payload size.",
                        retryable=True,
                    )

                ordered = sorted(raw_data, key=lambda item: int(item.get("index", 0)))
                for item in ordered:
                    vec = item.get("embedding")
                    if not isinstance(vec, list) or len(vec) != target_dim:
                        actual = len(vec) if isinstance(vec, list) else type(vec).__name__
                        raise EmbeddingError(
                            f"Embedding vector dimension mismatch: expected {target_dim}, got {actual}",
                            retryable=False,
                        )
                    all_vectors.append([float(v) for v in vec])

        return all_vectors

    async def embed_query(
        self,
        text: str,
        *,
        model: str | None = None,
        dimensions: int | None = None,
    ) -> list[float]:
        """Generate a single embedding vector for semantic search queries."""
        vectors = await self.embed_texts([text], model=model, dimensions=dimensions)
        return vectors[0]


def create_embedding_adapter(config: Settings = settings) -> EmbeddingProvider:
    """Instantiate the configured embedding adapter (Gemini by default, or OpenAI)."""
    provider = config.embedding_provider.strip().lower()
    if provider == "openai" and not config.embedding_model.lower().startswith("gemini-"):
        return OpenAIEmbeddingAdapter(config=config)
    return GeminiEmbeddingAdapter(config=config)
