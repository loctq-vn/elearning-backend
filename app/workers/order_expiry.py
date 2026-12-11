"""Expired order handling worker (Architecture 10 §7.3, §8.2)."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models.schema import Order, OrderStatus
from app.db.session import async_session_factory

logger = logging.getLogger("worker.order_expiry")

ORDER_EXPIRY_POLL_SECONDS = 30.0


async def expire_pending_orders(
    *,
    session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
    now: datetime | None = None,
) -> int:
    """Mark all overdue pending orders as ``expired`` in one atomic UPDATE."""
    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)

    async with session_factory() as session:
        stmt = (
            update(Order)
            .where(
                Order.status == OrderStatus.PENDING,
                Order.expires_at <= current,
            )
            .values(status=OrderStatus.EXPIRED, updated_at=current)
        )
        result = await session.execute(stmt)
        expired_count = int(getattr(result, "rowcount", 0) or 0)
        await session.commit()
        if expired_count > 0:
            logger.info("Expired %d overdue pending order(s)", expired_count)
        return expired_count


class OrderExpiryWorker:
    """Standalone background loop expiring overdue pending orders."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
        poll_interval: float = ORDER_EXPIRY_POLL_SECONDS,
    ) -> None:
        self.session_factory = session_factory
        self.poll_interval = poll_interval
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    async def run_once(self, *, now: datetime | None = None) -> int:
        return await expire_pending_orders(session_factory=self.session_factory, now=now)

    async def run_forever(self) -> None:
        logger.info("Order expiry worker started (poll_interval=%ss)", self.poll_interval)
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except Exception:
                logger.exception("Error while expiring pending orders")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval)
            except asyncio.TimeoutError:
                pass
        logger.info("Order expiry worker stopped")


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    worker = OrderExpiryWorker()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except NotImplementedError:
            pass
    await worker.run_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        sys.exit(0)
