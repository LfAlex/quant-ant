"""实时分钟快照的有界订阅扇出。"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from quant.intraday.confirm import RealtimeSource
from quant.intraday.strategy import IntradaySnapshot


@dataclass(eq=False)
class _Subscription:
    symbol: str
    view: str
    period: str
    adjust: str
    queue: asyncio.Queue[dict[str, Any]]
    seq: int = 0
    last: IntradaySnapshot | None = None


class RealtimeHub:
    """单上游消费，并按标的向多个有界订阅队列扇出。"""

    def __init__(self, source: RealtimeSource, queue_size: int = 100) -> None:
        if queue_size < 1:
            raise ValueError("queue_size 至少为 1")
        self.source = source
        self.queue_size = queue_size
        self._task: asyncio.Task[None] | None = None
        self._subscriptions: dict[str, dict[asyncio.Queue[dict[str, Any]], _Subscription]] = {}
        self._source_name = _source_name(source)

    @property
    def available(self) -> bool:
        return self.source.available()

    @property
    def reason(self) -> str | None:
        if self.available:
            return None
        return str(getattr(self.source, "reason", "实时行情源不可用"))

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        if not self.available:
            return
        self._task = asyncio.create_task(self._consume())

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        for subscriptions in self._subscriptions.values():
            for subscription in subscriptions.values():
                _drain(subscription.queue)
        self._subscriptions.clear()

    def subscribe(
        self,
        symbol: str,
        view: str = "kline",
        period: str = "day",
        adjust: str = "qfq",
    ) -> asyncio.Queue[dict[str, Any]]:
        normalized = symbol.upper()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self.queue_size)
        subscription = _Subscription(normalized, view, period, adjust, queue)
        self._subscriptions.setdefault(normalized, {})[queue] = subscription
        return queue

    def unsubscribe(self, symbol: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        normalized = symbol.upper()
        subscriptions = self._subscriptions.get(normalized)
        if subscriptions is None:
            return
        subscriptions.pop(queue, None)
        if not subscriptions:
            self._subscriptions.pop(normalized, None)

    async def _consume(self) -> None:
        try:
            iterator = await asyncio.to_thread(lambda: iter(self.source.snapshots()))
            while True:
                snapshot = await asyncio.to_thread(next, iterator, None)
                if snapshot is None:
                    return
                self._publish(snapshot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._publish_error(str(exc) or type(exc).__name__)

    def _publish(self, snapshot: IntradaySnapshot) -> None:
        subscriptions = self._subscriptions.get(snapshot.symbol.upper())
        if not subscriptions:
            return
        for subscription in tuple(subscriptions.values()):
            last = subscription.last
            if last is not None:
                if snapshot.datetime < last.datetime:
                    continue
                if snapshot.datetime == last.datetime and _same_bar(snapshot, last):
                    continue

            seq = subscription.seq + 1
            message: dict[str, Any] = {
                "type": "bar",
                "seq": seq,
                "symbol": subscription.symbol,
                "view": subscription.view,
                "period": subscription.period,
                "adjust": subscription.adjust,
                "bar_status": "forming",
                "source": self._source_name,
                "bar": {
                    "time": snapshot.datetime.isoformat(),
                    "open": snapshot.open,
                    "high": snapshot.high,
                    "low": snapshot.low,
                    "close": snapshot.close,
                    "volume": snapshot.volume,
                    "amount": snapshot.amount,
                },
            }
            if subscription.queue.full():
                _drain(subscription.queue)
                message = {"type": "reset", "seq": seq, "reason": "sequence_gap"}
            subscription.queue.put_nowait(message)
            subscription.seq = seq
            subscription.last = snapshot

    def _publish_error(self, reason: str) -> None:
        for subscriptions in self._subscriptions.values():
            for subscription in subscriptions.values():
                if subscription.queue.full():
                    _drain(subscription.queue)
                subscription.seq += 1
                subscription.queue.put_nowait(
                    {
                        "type": "status",
                        "seq": subscription.seq,
                        "status": "error",
                        "reason": reason,
                    }
                )


def _same_bar(left: IntradaySnapshot, right: IntradaySnapshot) -> bool:
    fields = ("open", "high", "low", "close", "volume", "amount")
    return all(getattr(left, field) == getattr(right, field) for field in fields)


def _drain(queue: asyncio.Queue[dict[str, Any]]) -> None:
    while True:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            return


def _source_name(source: RealtimeSource) -> str:
    name = type(source).__name__.lower()
    if name.endswith("source"):
        name = name[: -len("source")]
    if name.endswith("realtime"):
        name = name[: -len("realtime")]
    return name


__all__ = ["RealtimeHub"]
