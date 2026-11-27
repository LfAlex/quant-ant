"""实时 K 线扇出测试。"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from quant.intraday.confirm import StaticRealtimeSource, UnavailableRealtimeSource
from quant.intraday.strategy import IntradaySnapshot
from quant.intraday.stream import RealtimeHub

SYMBOL = "600000.SH"
START = datetime(2026, 11, 14, 9, 31)


def make_snapshot(
    minute: int = 0,
    *,
    close: float = 10.0,
    symbol: str = SYMBOL,
) -> IntradaySnapshot:
    return IntradaySnapshot(
        symbol=symbol,
        datetime=START + timedelta(minutes=minute),
        open=close - 0.1,
        high=close + 0.1,
        low=close - 0.2,
        close=close,
        volume=1_000.0 + minute,
        amount=close * (1_000.0 + minute),
    )


async def next_message(queue: asyncio.Queue[dict[str, Any]]) -> dict[str, Any]:
    return await asyncio.wait_for(queue.get(), timeout=1)


def test_new_minute_and_same_minute_correction():
    async def scenario():
        original = make_snapshot()
        source = StaticRealtimeSource(
            [original, replace(original, close=10.1), make_snapshot(1, close=10.2)]
        )
        hub = RealtimeHub(source)
        queue = hub.subscribe("600000.sh", view="intraday", period="1min", adjust="raw")
        await hub.start()

        messages = [await next_message(queue) for _ in range(3)]
        assert [message["seq"] for message in messages] == [1, 2, 3]
        assert [message["bar"]["close"] for message in messages] == [10.0, 10.1, 10.2]
        assert messages[0] == {
            "type": "bar",
            "seq": 1,
            "symbol": SYMBOL,
            "view": "intraday",
            "period": "1min",
            "adjust": "raw",
            "bar_status": "forming",
            "source": "static",
            "bar": {
                "time": "2026-11-14T09:31:00",
                "open": 9.9,
                "high": 10.1,
                "low": 9.8,
                "close": 10.0,
                "volume": 1000.0,
                "amount": 10000.0,
            },
        }
        assert queue.empty()
        await hub.stop()

    asyncio.run(scenario())


def test_duplicate_and_out_of_order_snapshots_are_ignored():
    async def scenario():
        original = make_snapshot()
        source = StaticRealtimeSource(
            [original, original, make_snapshot(-1, close=9.8), make_snapshot(1)]
        )
        hub = RealtimeHub(source)
        queue = hub.subscribe(SYMBOL)
        await hub.start()

        first = await next_message(queue)
        second = await next_message(queue)
        assert first["bar"]["time"] == "2026-11-14T09:31:00"
        assert second["bar"]["time"] == "2026-11-14T09:32:00"
        assert second["seq"] == 2
        assert queue.empty()
        await hub.stop()

    asyncio.run(scenario())


def test_full_queue_resets_then_resumes_with_next_sequence():
    async def scenario():
        second_processed = threading.Event()
        release = threading.Event()
        first = make_snapshot()
        second = make_snapshot(1)

        class GatedRealtimeSource:
            def available(self) -> bool:
                return True

            def snapshots(self):
                yield first
                yield second
                second_processed.set()
                release.wait(1)
                yield replace(second, close=10.5)

        hub = RealtimeHub(GatedRealtimeSource(), queue_size=1)
        queue = hub.subscribe(SYMBOL)
        try:
            await hub.start()
            assert await asyncio.to_thread(second_processed.wait, 1)
            assert await next_message(queue) == {
                "type": "reset",
                "seq": 2,
                "reason": "sequence_gap",
            }
            release.set()
            correction = await next_message(queue)
            assert correction["type"] == "bar"
            assert correction["seq"] == 3
            assert correction["bar"]["close"] == 10.5
            assert queue.empty()
        finally:
            release.set()
            await hub.stop()

    asyncio.run(scenario())


def test_multiple_clients_receive_independent_sequences():
    async def scenario():
        source = StaticRealtimeSource(
            [make_snapshot(), make_snapshot(symbol="000001.SZ"), make_snapshot(1)]
        )
        hub = RealtimeHub(source)
        first = hub.subscribe(SYMBOL)
        second = hub.subscribe(SYMBOL, view="intraday", period="1min")
        other = hub.subscribe("000001.SZ")
        await hub.start()

        first_messages = [await next_message(first) for _ in range(2)]
        second_messages = [await next_message(second) for _ in range(2)]
        assert [message["seq"] for message in first_messages] == [1, 2]
        assert [message["seq"] for message in second_messages] == [1, 2]
        assert second_messages[0]["view"] == "intraday"
        assert second_messages[0]["period"] == "1min"
        assert (await next_message(other))["symbol"] == "000001.SZ"
        hub.unsubscribe(SYMBOL.lower(), second)
        await hub.stop()

    asyncio.run(scenario())


def test_stop_cancels_consumer_and_clears_queues_idempotently():
    async def scenario():
        started = threading.Event()
        release = threading.Event()

        class BlockingRealtimeSource:
            def available(self) -> bool:
                return True

            def snapshots(self):
                started.set()
                release.wait(1)
                return iter(())

        hub = RealtimeHub(BlockingRealtimeSource())
        queue = hub.subscribe(SYMBOL)
        queue.put_nowait({"type": "pending"})
        try:
            await hub.start()
            assert await asyncio.to_thread(started.wait, 1)
            await asyncio.wait_for(hub.stop(), timeout=1)
            assert queue.empty()
            await hub.stop()
        finally:
            release.set()

    asyncio.run(scenario())


def test_unavailable_source_does_not_start_consumption():
    async def scenario():
        hub = RealtimeHub(UnavailableRealtimeSource("未配置实时行情"))
        queue = hub.subscribe(SYMBOL)
        assert not hub.available
        assert hub.reason == "未配置实时行情"
        await hub.start()
        await asyncio.sleep(0)
        assert queue.empty()
        await hub.stop()

    asyncio.run(scenario())


def test_upstream_error_is_bounded_status_not_a_bar():
    async def scenario():
        class BrokenRealtimeSource:
            def available(self) -> bool:
                return True

            def snapshots(self):
                raise RuntimeError("upstream failed")

        hub = RealtimeHub(BrokenRealtimeSource(), queue_size=1)
        queue = hub.subscribe(SYMBOL)
        queue.put_nowait({"type": "stale"})
        await hub.start()

        message = await next_message(queue)
        if message["type"] == "stale":
            message = await next_message(queue)
        assert message == {
            "type": "status",
            "seq": 1,
            "status": "error",
            "reason": "upstream failed",
        }
        assert queue.empty()
        await hub.stop()

    asyncio.run(scenario())
