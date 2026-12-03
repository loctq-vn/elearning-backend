"""Rate limiting and daily quota helpers (in-memory unit helpers + durable PostgreSQL rate limiter)."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError
from app.db.models.schema import AIRateLimitEvent
from app.db.session import async_session_factory

DEFAULT_AI_RATE_LIMIT_PER_MINUTE = 10
DEFAULT_AI_RATE_WINDOW_SECONDS = 60


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window rate limiter keyed by user/action."""

    def __init__(self, *, time_fn: Callable[[], float] = time.monotonic) -> None:
        self._time_fn = time_fn
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check_and_record(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
        now: float | None = None,
    ) -> tuple[bool, int]:
        """Record one request if below ``limit``; otherwise return ``(False, retry_after_s)``."""
        if limit <= 0:
            return False, max(1, window_seconds)

        current = self._time_fn() if now is None else now
        cutoff = current - window_seconds

        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._buckets[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(window_seconds - (current - bucket[0])))
                return False, retry_after

            bucket.append(current)
            return True, 0

    def reset(self) -> None:
        """Clear all recorded request timestamps (intended for tests)."""
        with self._lock:
            self._buckets.clear()


class DailyQuotaTracker:
    """Thread-safe per-user daily usage counter keyed by ``(user_id, local_day_iso)``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[UUID, str], int] = {}

    def get_used(self, key: tuple[UUID, str]) -> int:
        with self._lock:
            return self._counts.get(key, 0)

    def increment(self, key: tuple[UUID, str]) -> int:
        with self._lock:
            # Prune stale keys from other days only when map grows noticeably.
            if len(self._counts) > 10_000:
                current_day = key[1]
                stale = [k for k in self._counts if k[1] != current_day]
                for k in stale:
                    del self._counts[k]
            next_val = self._counts.get(key, 0) + 1
            self._counts[key] = next_val
            return next_val

    def reset(self) -> None:
        """Clear all recorded daily counts (intended for tests)."""
        with self._lock:
            self._counts.clear()


ai_rate_limiter = SlidingWindowRateLimiter()
summary_quota_tracker = DailyQuotaTracker()


def enforce_ai_rate_limit(
    *,
    user_id: UUID,
    action: str,
    limit: int = DEFAULT_AI_RATE_LIMIT_PER_MINUTE,
    window_seconds: int = DEFAULT_AI_RATE_WINDOW_SECONDS,
    limiter: SlidingWindowRateLimiter | None = None,
) -> None:
    """Enforce per-user request-per-minute limit using in-memory sliding window (unit tests)."""
    active_limiter = limiter or ai_rate_limiter
    allowed, retry_after = active_limiter.check_and_record(
        f"{action}:{user_id}",
        limit=limit,
        window_seconds=window_seconds,
    )
    if not allowed:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message=f"Bạn gửi yêu cầu quá nhanh. Vui lòng thử lại sau {retry_after} giây.",
            details={
                "retry_after_seconds": retry_after,
                "limit_per_minute": limit,
            },
            headers={"Retry-After": str(retry_after)},
        )


async def enforce_ai_rate_limit_db(
    *,
    user_id: UUID,
    action: str,
    limit: int = DEFAULT_AI_RATE_LIMIT_PER_MINUTE,
    window_seconds: int = DEFAULT_AI_RATE_WINDOW_SECONDS,
    session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
    now: datetime | None = None,
) -> None:
    """Enforce per-user sliding-window rate limit atomically in PostgreSQL across workers."""
    if limit <= 0:
        retry_after = max(1, window_seconds)
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message=f"Bạn gửi yêu cầu quá nhanh. Vui lòng thử lại sau {retry_after} giây.",
            details={"retry_after_seconds": retry_after, "limit_per_minute": limit},
            headers={"Retry-After": str(retry_after)},
        )

    bucket_key = f"{action}:{user_id}"
    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    cutoff = current - timedelta(seconds=window_seconds)

    async with session_factory() as session:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:bucket_key))"),
            {"bucket_key": bucket_key},
        )
        await session.execute(
            delete(AIRateLimitEvent).where(
                AIRateLimitEvent.bucket_key == bucket_key,
                AIRateLimitEvent.created_at <= cutoff,
            )
        )
        existing = list(
            (
                await session.execute(
                    select(AIRateLimitEvent.created_at)
                    .where(AIRateLimitEvent.bucket_key == bucket_key)
                    .order_by(AIRateLimitEvent.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        if len(existing) >= limit:
            oldest = existing[0]
            if oldest.tzinfo is None:
                oldest = oldest.replace(tzinfo=timezone.utc)
            elapsed = max(0.0, (current - oldest).total_seconds())
            retry_after = max(1, math.ceil(window_seconds - elapsed))
            await session.commit()
            raise AppError(
                status_code=429,
                code="RATE_LIMITED",
                message=f"Bạn gửi yêu cầu quá nhanh. Vui lòng thử lại sau {retry_after} giây.",
                details={
                    "retry_after_seconds": retry_after,
                    "limit_per_minute": limit,
                },
                headers={"Retry-After": str(retry_after)},
            )

        session.add(
            AIRateLimitEvent(
                id=uuid4(),
                bucket_key=bucket_key,
                created_at=current,
            )
        )
        await session.commit()


async def clear_user_ai_rate_limits(
    *,
    user_id: UUID,
    action: str | None = None,
    session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
) -> None:
    """Delete recorded rate-limit events for ``user_id`` (intended for tests)."""
    async with session_factory() as session:
        stmt = delete(AIRateLimitEvent)
        if action is not None:
            stmt = stmt.where(AIRateLimitEvent.bucket_key == f"{action}:{user_id}")
        else:
            stmt = stmt.where(AIRateLimitEvent.bucket_key.like(f"%:{user_id}"))
        await session.execute(stmt)
        await session.commit()
