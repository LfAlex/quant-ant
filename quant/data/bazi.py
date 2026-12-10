"""上市日八字：按上市日期当日 09:00（巳时）换算农历与四柱。

- 年柱按农历年（立春分界由 lunar-python 处理），月柱按节气，日柱、时柱按时辰。
- 结果在个股首次入库时计算并落库（stock.list_lunar / stock.bazi），
  供八字因子与个股详情展示使用；历史存量用 scripts/backfill_bazi.py 回填。
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from quant.core.logger import logger

LIST_HOUR = 9  # 上市日 09:00 视为巳时


def compute_bazi(list_date: date) -> dict[str, Any]:
    """返回 {lunar_date, lunar_year/month/day, year, month, day, hour, text}。"""
    from lunar_python import Solar

    solar = Solar.fromYmdHms(list_date.year, list_date.month, list_date.day, LIST_HOUR, 0, 0)
    lunar = solar.getLunar()
    eight = lunar.getEightChar()
    pillars = {
        "year": eight.getYear(),
        "month": eight.getMonth(),
        "day": eight.getDay(),
        "hour": eight.getTime(),
    }
    return {
        "lunar_date": lunar.toString(),
        "lunar_year": int(lunar.getYear()),
        "lunar_month": int(lunar.getMonth()),
        "lunar_day": int(lunar.getDay()),
        **pillars,
        "text": " ".join(pillars.values()),
    }


def bazi_wuxing(pillars: dict[str, Any]) -> dict[str, int]:
    """四柱天干地支的五行计数（木火土金水），供因子/展示扩展使用。"""
    counts = {"木": 0, "火": 0, "土": 0, "金": 0, "水": 0}
    for key in ("year", "month", "day", "hour"):
        pillar = str(pillars.get(key) or "")
        if len(pillar) != 2:
            continue
        for char in pillar:
            element = _element_of(char)
            if element is not None:
                counts[element] += 1
    return counts


_ELEMENT_BY_GAN = {
    "甲": "木",
    "乙": "木",
    "丙": "火",
    "丁": "火",
    "戊": "土",
    "己": "土",
    "庚": "金",
    "辛": "金",
    "壬": "水",
    "癸": "水",
}
_ELEMENT_BY_ZHI = {
    "寅": "木",
    "卯": "木",
    "巳": "火",
    "午": "火",
    "辰": "土",
    "戌": "土",
    "丑": "土",
    "未": "土",
    "申": "金",
    "酉": "金",
    "亥": "水",
    "子": "水",
}


def _element_of(char: str) -> str | None:
    return _ELEMENT_BY_GAN.get(char) or _ELEMENT_BY_ZHI.get(char)


def backfill_bazi(conn: Any, *, batch_size: int = 200) -> dict[str, int]:
    """为缺八字的存量个股补齐；返回 {updated, skipped, failed}。"""
    updated = skipped = failed = 0
    while True:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT symbol, list_date FROM stock
                WHERE bazi IS NULL AND list_date IS NOT NULL
                ORDER BY symbol LIMIT %s
                """,
                (batch_size,),
            )
            rows = cur.fetchall()
        if not rows:
            break
        payload = []
        for symbol, list_date in rows:
            if list_date is None:
                skipped += 1
                continue
            try:
                values = compute_bazi(list_date)
            except Exception as exc:  # noqa: BLE001 - 单只失败不影响整批
                failed += 1
                logger.warning("八字计算失败 {}（上市 {}）：{}", symbol, list_date, exc)
                continue
            payload.append((symbol, values["lunar_date"], values))
        if not payload:
            break
        with conn.cursor() as cur:
            cur.executemany(
                "UPDATE stock SET list_lunar = %s, bazi = %s::jsonb "
                "WHERE symbol = %s AND bazi IS NULL",
                [
                    (lunar, json.dumps(values, ensure_ascii=False), symbol)
                    for symbol, lunar, values in payload
                ],
            )
            updated += cur.rowcount
        if len(rows) < batch_size:
            break
    return {"updated": updated, "skipped": skipped, "failed": failed}


__all__ = ["LIST_HOUR", "backfill_bazi", "bazi_wuxing", "compute_bazi"]
