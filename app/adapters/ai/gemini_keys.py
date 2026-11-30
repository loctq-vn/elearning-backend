"""Thread/async-safe Gemini API key pool with round-robin and rate-limit cooldown."""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence

DEFAULT_COOLDOWN_SECONDS = 60.0


class GeminiKeyPool:
    """Distributes requests across multiple Gemini API keys with cooldown on 429/503."""

    def __init__(self, keys: Sequence[str], *, default_cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS) -> None:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in keys:
            key = raw.strip()
            if key and key not in seen:
                cleaned.append(key)
                seen.add(key)

        self._keys = cleaned
        self._default_cooldown = max(1.0, default_cooldown_seconds)
        self._cooldown_until: dict[str, float] = {}
        self._cursor = 0
        self._lock = threading.Lock()

    @property
    def has_keys(self) -> bool:
        """Return True when at least one Gemini API key is configured."""
        return len(self._keys) > 0

    @property
    def keys(self) -> tuple[str, ...]:
        """Return configured keys in deterministic order."""
        return tuple(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def get_candidate_keys(self, *, now: float | None = None) -> list[str]:
        """Return available keys ordered round-robin; exclude keys currently in cooldown."""
        if not self._keys:
            return []

        current = time.monotonic() if now is None else now
        with self._lock:
            n = len(self._keys)
            start = self._cursor % n
            self._cursor = (self._cursor + 1) % n

            available: list[str] = []
            for offset in range(n):
                key = self._keys[(start + offset) % n]
                until = self._cooldown_until.get(key, 0.0)
                if until <= current:
                    available.append(key)
            return available

    def mark_rate_limited(
        self,
        key: str,
        *,
        retry_after_seconds: float | None = None,
        now: float | None = None,
    ) -> float:
        """Place ``key`` in cooldown until ``now + cooldown`` and return cooldown duration."""
        current = time.monotonic() if now is None else now
        cooldown = (
            max(1.0, float(retry_after_seconds))
            if retry_after_seconds is not None and retry_after_seconds > 0
            else self._default_cooldown
        )
        with self._lock:
            self._cooldown_until[key] = max(self._cooldown_until.get(key, 0.0), current + cooldown)
        return cooldown

    def soonest_available_in(self, *, now: float | None = None) -> float:
        """Return seconds until the earliest cooling-down key becomes available again."""
        if not self._keys:
            return 0.0
        current = time.monotonic() if now is None else now
        with self._lock:
            waits = [max(0.0, self._cooldown_until.get(k, 0.0) - current) for k in self._keys]
        return min(waits) if waits else 0.0
