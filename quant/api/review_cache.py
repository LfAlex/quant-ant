"""复盘模板结果缓存（票：复盘归因加载优化）。

复盘数据按交易日静态：收盘后结果不再变化，补跑历史只会成批写入本地表。
缓存键 = (模板类型, 交易日, 数据版本)，其中数据版本取
``alt_data_coverage`` 该交易日最近的 ``fetched_at``，补数写入后版本变化
会让旧缓存自动失效，跨进程补数也能感知。

另外提供统一失效入口 ``invalidate_review_cache``：日终/复盘任务跑完后
主动清空结果缓存与日线截面缓存。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import date
from typing import Any

from quant.market_review import invalidate_frame_cache

_CACHE: dict[tuple[str, date, str], tuple[float, dict[str, Any]]] = {}
_LOCK = threading.Lock()
_TTL_STATIC = 3600.0
_TTL_TODAY = 60.0
_MAX_ENTRIES = 240


def _ttl(trade_date: date) -> float:
    return _TTL_TODAY if trade_date >= date.today() else _TTL_STATIC


def review_version(conn: Any, trade_date: date) -> str:
    """数据版本：补采写入 alt_data_coverage 后值变化，缓存 key 随之变化。"""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT max(fetched_at)::text FROM alt_data_coverage WHERE trade_date = %s",
                (trade_date,),
            )
            row = cur.fetchone()
        return str(row[0]) if row and row[0] else ""
    except Exception:  # noqa: BLE001 - 表缺失/权限异常时退化为无版本，不影响主流程
        with suppress(Exception):
            conn.rollback()
        return ""


def review_cached(
    kind: str,
    trade_date: date,
    version: str,
    producer: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """读取模板结果；未命中时才执行 producer（含 SQL 与 Python 聚合）。"""
    key = (kind, trade_date, version or "")
    now = time.monotonic()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and now - hit[0] < _ttl(trade_date):
            return hit[1]
    payload = producer()
    with _LOCK:
        stale_keys = [
            item for item in _CACHE if item[0] == kind and item[1] == trade_date and item != key
        ]
        for stale in stale_keys:
            _CACHE.pop(stale, None)
        _CACHE[key] = (time.monotonic(), payload)
        if len(_CACHE) > _MAX_ENTRIES:
            for stale in sorted(_CACHE, key=lambda item: _CACHE[item][0])[
                : len(_CACHE) - _MAX_ENTRIES
            ]:
                _CACHE.pop(stale, None)
    return payload


def invalidate_review_cache() -> int:
    """复盘数据补采后清空结果缓存与日线截面缓存，返回清理条数。"""
    with _LOCK:
        count = len(_CACHE)
        _CACHE.clear()
    return count + invalidate_frame_cache()


def cache_size() -> int:
    """当前结果缓存条数（测试/诊断用）。"""
    with _LOCK:
        return len(_CACHE)
