"""票 28 测试：估值双源、申万行业映射、概念成分存储。"""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import akshare as ak
import pandas as pd

from quant.data.concept import ConceptMember, load_concept_members, store_concept_members
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from scripts.ingest_industry import _to_mappings


def test_akshare_fetch_valuation(monkeypatch) -> None:
    adapter = AkShareAdapter()
    frame = pd.DataFrame(
        {
            "数据日期": ["2024-01-02", "2024-01-03", "2025-01-02"],
            "PE(TTM)": [36.48, 37.10, 40.0],
            "市净率": [9.66, 9.83, 10.0],
        }
    )
    monkeypatch.setattr(adapter, "_call", lambda *args, **kwargs: frame)
    out = adapter.fetch_valuation("600519.SH", date(2024, 1, 1), date(2024, 12, 31))
    assert len(out) == 2
    assert out["pe_ttm"].tolist() == [36.48, 37.10]


class _FakeRs:
    def __init__(self, fields: list[str], rows: list[list[str]]) -> None:
        self.fields = fields
        self._rows = rows
        self.error_code = "0"
        self.error_msg = ""

    def next(self) -> bool:
        return bool(self._rows)

    def get_row_data(self) -> list[str]:
        return self._rows.pop(0)


def test_baostock_fetch_valuation(monkeypatch) -> None:
    adapter = BaostockAdapter()
    rs = _FakeRs(["date", "peTTM", "pbMRQ"], [["2024-01-02", "29.73", "9.71"]])
    monkeypatch.setattr(adapter, "_call", lambda *args, **kwargs: rs)
    out = adapter.fetch_valuation("600519.SH", date(2024, 1, 1), date(2024, 1, 10))
    assert len(out) == 1
    assert out.iloc[0]["pb"] == 9.71


def test_baostock_fetch_industry_parses_code(monkeypatch) -> None:
    adapter = BaostockAdapter()
    monkeypatch.setattr(
        adapter,
        "_query_rows",
        lambda *args, **kwargs: [
            {
                "updateDate": "2026-10-26",
                "code": "sh.600519",
                "industry": "C15酒、饮料和精制茶制造业",
            },
            {"updateDate": "2026-10-26", "code": "sh.600000", "industry": ""},
        ],
    )
    out = adapter.fetch_industry(date(2026, 10, 26))
    assert len(out) == 1
    assert out.iloc[0]["symbol"] == "600519.SH"
    assert out.iloc[0]["sw_code"] == "C15"
    assert out.iloc[0]["sw_name"] == "酒、饮料和精制茶制造业"


def test_akshare_fetch_sw_industry(monkeypatch) -> None:
    adapter = AkShareAdapter()
    second = pd.DataFrame(
        [
            {"行业代码": "801125.SI", "行业名称": "白酒Ⅱ", "上级行业": "食品饮料"},
            {"行业代码": "801126.SI", "行业名称": "啤酒", "上级行业": "食品饮料"},
        ]
    )
    cons = {
        "801125": pd.DataFrame({"证券代码": [600519, 1], "计入日期": ["2021-12-13", "2021-12-13"]}),
        "801126": pd.DataFrame({"证券代码": [600600], "计入日期": ["2021-12-13"]}),
    }

    def fake_call(fn, **kwargs):
        if fn is ak.sw_index_second_info:
            return second
        return cons[kwargs["symbol"]]

    monkeypatch.setattr(adapter, "_call", fake_call)
    out = adapter.fetch_sw_industry()
    assert len(out) == 3
    assert "600519.SH" in set(out["symbol"])
    mappings = _to_mappings(out)
    # 二级行业名才是主口径（历史 bug：曾把上级行业写进 sw_name）
    assert mappings[0].sw_name == "白酒Ⅱ"
    assert mappings[0].parent_name == "食品饮料"
    assert mappings[0].effective_date == date(2021, 12, 13)


def test_store_concept_members() -> None:
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    members = [
        ConceptMember(date(2026, 10, 30), "白酒", "600519.SH", "akshare_em"),
        ConceptMember(date(2026, 10, 30), "白酒", "000858.SZ", "akshare_em"),
    ]
    assert store_concept_members(conn, members) == 2
    cursor.executemany.assert_called_once()


def test_load_concept_members_empty(monkeypatch) -> None:
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    cursor.fetchone.return_value = (None,)
    out = load_concept_members(conn)
    assert out.empty
