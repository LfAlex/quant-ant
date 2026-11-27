"""行业口径回归：申万二级取值、东财行业挑选规则。

历史 bug：申万代码 801081 是「半导体」，但入库时把 sw_name 写成了上级行业「电子」，
导致个股页显示的是 31 个一级大类，看不出半导体/消费电子。
"""

from __future__ import annotations

import pandas as pd

from quant.data.ingestion.akshare_adapter import _optional_symbol
from scripts.ingest_em_boards import pick_industry


def _frame(rows: list[tuple[str, str, str, str, float | None]]) -> pd.DataFrame:
    return pd.DataFrame(
        rows,
        columns=["symbol", "board_code", "board_name", "board_type", "board_level"],
    )


def test_prefers_second_level_industry() -> None:
    frame = _frame(
        [
            ("603986.SH", "1", "电子", "行业", 1),
            ("603986.SH", "2", "半导体", "行业", 2),
            ("603986.SH", "3", "数字芯片设计", "行业", 3),
        ]
    )

    picked = pick_industry(frame)

    assert list(picked["board_name"]) == ["半导体"]


def test_falls_back_to_first_level_when_second_missing() -> None:
    frame = _frame(
        [
            ("600000.SH", "1", "银行", "行业", 1),
            ("600000.SH", "9", "上海板块", "板块", None),
        ]
    )

    picked = pick_industry(frame)

    assert list(picked["board_name"]) == ["银行"]


def test_one_row_per_symbol() -> None:
    frame = _frame(
        [
            ("000001.SZ", "1", "银行", "行业", 1),
            ("000001.SZ", "2", "股份制银行", "行业", 2),
            ("600000.SH", "1", "银行", "行业", 1),
            ("600000.SH", "3", "城商行", "行业", 2),
        ]
    )

    picked = pick_industry(frame)

    assert len(picked) == 2
    assert set(picked["board_name"]) == {"股份制银行", "城商行"}


def test_b_share_symbols_are_skipped() -> None:
    """B 股（200xxx/900xxx）不在 A 股股票池，返回 None 由调用方跳过。"""
    assert _optional_symbol("200011") is None
    assert _optional_symbol("900901") is None
    assert _optional_symbol("603986") == "603986.SH"
    assert _optional_symbol("000001") == "000001.SZ"
