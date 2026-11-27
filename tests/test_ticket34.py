"""票 34 测试：概念成分 + 板块因子 + 龙头/机构抱团配置。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from quant.data.concept import ConceptMember, store_concept_members
from quant.data.ingestion import akshare_adapter
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.factor.engine import FactorData
from quant.factor.factors.institution import (
    pe_pct_3y,
    roe_stable_8q,
    turnover_low,
)
from quant.factor.factors.sector import leader_rank, sector_strength, turnover_agg
from quant.strategy.config import StrategyConfig, validate_strategy_config
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.factory import FACTORY_CONFIGS, get_factory_config
from quant.strategy.leader import build_leader_pool

# ---- 概念源：东财、同花顺失败切新浪 ----


class _ThsResponse:
    def __init__(self, text: str) -> None:
        self.text = text
        self.encoding = ""

    def raise_for_status(self) -> None:
        return None


def _ths_html(codes: list[str], current: int = 1, total: int = 1) -> str:
    rows = "".join(f"<tr><td>{code}</td></tr>" for code in codes)
    return (
        f"<html><body><table><tr><th>代码</th></tr>{rows}</table>"
        f'<span class="page_info">{current}/{total}</span></body></html>'
    )


def test_concept_fetch_falls_back_to_sina(monkeypatch: pytest.MonkeyPatch) -> None:
    def _direct(fn, attempts=4, **kwargs):
        return fn(**kwargs)

    monkeypatch.setattr(akshare_adapter, "call_with_backoff", _direct)
    ak = akshare_adapter.ak

    def _fail(*args):
        raise ConnectionError("eastmoney blocked")

    def _spot(indicator: str):
        assert indicator == "概念"
        return pd.DataFrame({"label": ["gn_a", "gn_b"], "板块": ["概念A", "概念B"]})

    def _detail(sector: str):
        codes = ["sh600000", "sz000001"] if sector == "gn_a" else ["sh600000"]
        return pd.DataFrame({"code": codes})

    monkeypatch.setattr(AkShareAdapter, "_fetch_concept_members_em", _fail)
    monkeypatch.setattr(ak, "stock_board_concept_name_ths", _fail)
    monkeypatch.setattr(ak, "stock_sector_spot", _spot)
    monkeypatch.setattr(ak, "stock_sector_detail", _detail)

    frame = AkShareAdapter(min_interval=0).fetch_concept_members()

    assert set(frame.columns) == {"concept_name", "symbol", "source"}
    assert set(frame["source"]) == {"akshare_sina"}
    assert set(frame["symbol"]) == {"600000.SH", "000001.SZ"}
    assert len(frame) == 3
    assert frame.drop_duplicates(["concept_name", "symbol"]).shape[0] == len(frame)


def test_concept_fetch_em_uses_headers_and_all_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    def _direct(fn, attempts=4, **kwargs):
        return fn(**kwargs)

    class _Response:
        def __init__(self, rows, total):
            self._payload = {"rc": 0, "data": {"diff": rows, "total": total}}

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    monkeypatch.setattr(akshare_adapter, "call_with_backoff", _direct)
    requested = []

    def _get(url, params, headers, timeout):
        requested.append((params["fs"], params["pn"]))
        assert headers["Referer"] == "https://quote.eastmoney.com/"
        if params["fs"].startswith("m:90"):
            return _Response([{"f12": "BK0001", "f14": "概念A"}], 1)
        if params["pn"] == "1":
            return _Response([{"f12": "600000", "f14": "浦发银行"}], 2)
        return _Response([{"f12": "1", "f14": "平安银行"}], 2)

    monkeypatch.setattr(akshare_adapter.requests, "get", _get)
    frame = AkShareAdapter(min_interval=0).fetch_concept_members(source="em")

    assert requested == [("m:90 t:3 f:!50", "1"), ("b:BK0001 f:!50", "1"), ("b:BK0001 f:!50", "2")]
    assert frame["symbol"].tolist() == ["600000.SH", "000001.SZ"]


def test_concept_fetch_ths_parses_all_concepts_and_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _direct(fn, attempts=4, **kwargs):
        return fn(**kwargs)

    def _fail(*args):
        raise ConnectionError("eastmoney blocked")

    def _unexpected_sina(indicator: str):
        raise AssertionError("THS 成功后不应请求新浪")

    monkeypatch.setattr(akshare_adapter, "call_with_backoff", _direct)
    ak = akshare_adapter.ak
    monkeypatch.setattr(AkShareAdapter, "_fetch_concept_members_em", _fail)
    monkeypatch.setattr(ak, "stock_sector_spot", _unexpected_sina)
    monkeypatch.setattr(
        ak,
        "stock_board_concept_name_ths",
        lambda: pd.DataFrame({"name": ["概念A", "概念B"], "code": ["308614", "300800"]}),
    )
    first_a = "https://q.10jqka.com.cn/gn/detail/code/308614/"
    second_a = "https://q.10jqka.com.cn/gn/detail/code/308614/page/2/"
    first_b = "https://q.10jqka.com.cn/gn/detail/code/300800/"
    responses = {
        first_a: _ThsResponse(_ths_html(["1", "600000"], current=1, total=2)),
        second_a: _ThsResponse(_ths_html(["300750"], current=2, total=2)),
        first_b: _ThsResponse(_ths_html(["830001"])),
    }
    requested: list[str] = []

    def _get(url: str, headers: dict[str, str], timeout: int):
        assert headers["User-Agent"].startswith("Mozilla/5.0")
        assert headers["Referer"] in {first_a, first_b}
        assert timeout == 30
        requested.append(url)
        return responses[url]

    monkeypatch.setattr(akshare_adapter.requests, "get", _get)

    frame = AkShareAdapter(min_interval=0).fetch_concept_members(source="auto")

    assert requested == [first_a, second_a, first_b]
    assert set(frame["source"]) == {"akshare_ths"}
    assert set(frame["concept_name"]) == {"概念A", "概念B"}
    assert set(frame["symbol"]) == {"000001.SZ", "600000.SH", "300750.SZ", "830001.BJ"}
    assert len(frame) == 4


def test_concept_fetch_ths_page_failure_is_explicit_and_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _direct(fn, attempts=4, **kwargs):
        return fn(**kwargs)

    monkeypatch.setattr(akshare_adapter, "call_with_backoff", _direct)
    monkeypatch.setattr(
        akshare_adapter.ak,
        "stock_board_concept_name_ths",
        lambda: pd.DataFrame({"name": ["概念A"], "code": ["308614"]}),
    )
    first = "https://q.10jqka.com.cn/gn/detail/code/308614/"

    def _get(url: str, headers: dict[str, str], timeout: int):
        if url == first:
            return _ThsResponse(_ths_html(["600000"], current=1, total=2))
        return _ThsResponse("<html><body>访问受限</body></html>")

    monkeypatch.setattr(akshare_adapter.requests, "get", _get)
    messages: list[str] = []
    sink_id = akshare_adapter.logger.add(
        lambda message: messages.append(str(message)), level="ERROR"
    )
    try:
        with pytest.raises(RuntimeError, match=r"第 2 页抓取失败.*不完整快照"):
            AkShareAdapter(min_interval=0).fetch_concept_members(source="ths")
    finally:
        akshare_adapter.logger.remove(sink_id)
    assert any("概念A(308614) 第 2 页抓取失败" in message for message in messages)


# ---- concept_member 可重复运行且保留日期 ----


class _ConceptCursor:
    def __init__(self, store: dict[tuple, ConceptMember]) -> None:
        self._store = store

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        assert "ON CONFLICT (snap_date, concept_name, symbol)" in sql
        for snap_date, concept_name, symbol, source in rows:
            self._store[(snap_date, concept_name, symbol)] = ConceptMember(
                snap_date=snap_date,
                concept_name=concept_name,
                symbol=symbol,
                source=source,
            )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _ConceptConn:
    def __init__(self) -> None:
        self.rows: dict[tuple, ConceptMember] = {}

    def cursor(self) -> _ConceptCursor:
        return _ConceptCursor(self.rows)


def test_concept_members_are_idempotent_and_keep_dates() -> None:
    conn = _ConceptConn()
    day1 = date(2026, 10, 29)
    day2 = date(2026, 10, 30)
    members = [
        ConceptMember(day1, "AI", "600000.SH", "akshare_sina"),
        ConceptMember(day1, "AI", "000001.SZ", "akshare_sina"),
    ]

    assert store_concept_members(conn, members) == 2
    assert store_concept_members(conn, members) == 2
    assert len(conn.rows) == 2

    store_concept_members(
        conn,
        [ConceptMember(day2, "AI", "600000.SH", "akshare_em")],
    )
    assert len(conn.rows) == 3
    assert conn.rows[(day1, "AI", "600000.SH")].source == "akshare_sina"
    assert conn.rows[(day2, "AI", "600000.SH")].source == "akshare_em"


# ---- 板块因子 ----


def _sector_data() -> tuple[FactorData, pd.DatetimeIndex]:
    dates = pd.bdate_range("2024-01-02", "2024-06-28")
    symbols = ["S1", "S2", "S3", "S4", "S5", "S6"]
    n = len(dates)
    close = pd.DataFrame(100.0, index=dates, columns=symbols)
    for symbol in symbols:
        drift = 0.004 if symbol in {"S1", "S2", "S3"} else 0.0
        close[symbol] = 100 * np.exp(np.cumsum(np.full(n, drift)))
        close[symbol] = close[symbol].round(4)
    amount = pd.DataFrame(
        {
            "S1": np.linspace(1e8, 9e8, n),
            "S2": np.full(n, 2e8),
            "S3": np.full(n, 1.5e8),
            "S4": np.full(n, 3e8),
            "S5": np.full(n, 1e8),
            "S6": np.full(n, 1e8),
        },
        index=dates,
    )
    turnover = pd.DataFrame(1.0, index=dates, columns=symbols)
    members = pd.DataFrame(
        [
            {"snap_date": date(2024, 2, 1), "concept_name": "A", "symbol": "S1"},
            {"snap_date": date(2024, 2, 1), "concept_name": "A", "symbol": "S2"},
            {"snap_date": date(2024, 2, 1), "concept_name": "A", "symbol": "S3"},
            {"snap_date": date(2024, 2, 1), "concept_name": "B", "symbol": "S3"},
            {"snap_date": date(2024, 2, 1), "concept_name": "B", "symbol": "S4"},
            {"snap_date": date(2024, 2, 1), "concept_name": "B", "symbol": "S5"},
            # 4 月起 S2 调出 A、调入 B：as-of 应在 4 月后改变归属
            {"snap_date": date(2024, 4, 1), "concept_name": "A", "symbol": "S1"},
            {"snap_date": date(2024, 4, 1), "concept_name": "A", "symbol": "S3"},
            {"snap_date": date(2024, 4, 1), "concept_name": "B", "symbol": "S2"},
            {"snap_date": date(2024, 4, 1), "concept_name": "B", "symbol": "S3"},
            {"snap_date": date(2024, 4, 1), "concept_name": "B", "symbol": "S4"},
            {"snap_date": date(2024, 4, 1), "concept_name": "B", "symbol": "S5"},
        ]
    )
    limit_pool = pd.DataFrame(
        [
            {
                "trade_date": dates[-1].date(),
                "symbol": "S1",
                "pool_type": "zt",
                "consec_boards": 1,
            }
        ]
    )
    data = FactorData(
        qfq_close=close,
        amount=amount,
        turnover_rate=turnover,
        concept_member=members,
        limit_pool=limit_pool,
    )
    return data, dates


def test_sector_factors_use_asof_membership_and_nonempty_cross_section() -> None:
    data, dates = _sector_data()

    strength = sector_strength(data, sector_strength._factor_spec.params)
    leader = leader_rank(data, leader_rank._factor_spec.params)
    turnover = turnover_agg(data, turnover_agg._factor_spec.params)

    for frame in (strength, leader, turnover):
        assert not frame.empty
        assert frame.shape[1] == 6
        # 首个快照（2024-02-01）之前没有成分，不伪造历史
        assert frame.loc[: pd.Timestamp("2024-01-31")].isna().all().all()
        assert frame.iloc[-1].notna().sum() >= 5

    last = dates[-1]
    assert strength.at[last, "S1"] > strength.at[last, "S4"]
    assert leader.at[last, "S1"] >= 0.75
    assert leader.at[last, "S1"] > leader.at[last, "S4"]
    assert turnover.at[last, "S1"] > turnover.at[last, "S4"]

    # S2 在 4 月后只属于 B，强度应回落到 B 的水平
    before = pd.Timestamp("2024-03-15")
    assert strength.at[before, "S2"] == pytest.approx(strength.at[before, "S1"])
    assert strength.at[last, "S2"] == pytest.approx(strength.at[last, "S4"])


def test_leader_pool_expands_top_sector_to_diffusion() -> None:
    data, dates = _sector_data()
    strength = sector_strength(data, sector_strength._factor_spec.params)
    leader = leader_rank(data, leader_rank._factor_spec.params)

    pool = build_leader_pool(
        dates[-1].date(),
        data.concept_member,
        {"sector_strength": strength, "leader_rank": leader},
        top_sectors=1,
        leaders_per_sector=1,
        diffusion_per_sector=2,
    )

    assert pool
    assert pool[0].symbol == "S1"
    assert pool[0].role == "leader"
    assert pool[0].concept_name == "A"
    roles = {item.symbol: item.role for item in pool}
    assert roles["S1"] == "leader"
    assert sum(1 for item in pool if item.concept_name == "A") >= 2


# ---- 机构抱团因子 ----


def _institution_data() -> tuple[FactorData, pd.DatetimeIndex]:
    dates = pd.bdate_range("2022-01-03", "2025-06-30")
    symbols = ["A", "B", "C"]
    n = len(dates)
    roe = pd.DataFrame(0.2, index=dates, columns=symbols)
    roe["B"] = 0.10
    roe.loc[dates[: n - 270], "C"] = np.nan  # 仅约 1 年历史
    pe = pd.DataFrame(index=dates, columns=symbols, dtype=float)
    pe["A"] = np.linspace(50, 10, n)  # 越来越便宜
    pe["B"] = np.linspace(10, 50, n)
    pe["C"] = 20.0
    turnover = pd.DataFrame(
        {"A": np.full(n, 0.5), "B": np.full(n, 5.0), "C": np.full(n, 1.0)},
        index=dates,
    )
    return FactorData(roe=roe, pe_ttm=pe, turnover_rate=turnover), dates


def test_institution_factors_semantics() -> None:
    data, dates = _institution_data()
    last = dates[-1]

    stable = roe_stable_8q(data, roe_stable_8q._factor_spec.params)
    assert stable.at[last, "A"] == 1.0
    assert stable.at[last, "B"] == 0.0
    assert pd.isna(stable.at[last, "C"])

    cheap = pe_pct_3y(data, pe_pct_3y._factor_spec.params)
    assert 0.0 <= cheap.at[last, "A"] <= 1.0
    assert cheap.at[last, "A"] > cheap.at[last, "B"]

    low_turnover = turnover_low(data, turnover_low._factor_spec.params)
    assert low_turnover.at[last, "A"] > low_turnover.at[last, "B"]
    assert low_turnover.at[last, "A"] == pytest.approx(1.0)
    assert low_turnover.at[last, "B"] == pytest.approx(1 / 3)


# ---- 龙头/机构抱团配置 ----


def test_new_factory_configs_validate_and_build() -> None:
    for name in ("龙头战法", "机构抱团"):
        assert name in FACTORY_CONFIGS
        assert validate_strategy_config(FACTORY_CONFIGS[name]) == []
        config = get_factory_config(name)
        assert config.factor_names
        assert sum(item.weight for item in config.factors) == pytest.approx(1.0)

    institution = get_factory_config("机构抱团")
    assert institution.filters.roe_min == pytest.approx(0.15)
    # 票 53：pe_pct_3y 面板宽度封顶（~310/5569）做硬约束等于常空榜，只留作打分因子
    assert institution.filters.factor_min == {"roe_stable_8q": 1.0, "turnover_low": 0.40}
    assert "pe_pct_3y" in institution.factor_names


def _constraint_fixture() -> tuple[StrategyConfig, dict[str, pd.DataFrame], pd.DataFrame]:
    day = date(2025, 1, 2)
    symbols = ["A", "B", "C"]
    meta = pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": 100.0,
            "industry": "电子",
            "roe": 0.20,
            "debt_ratio": 0.4,
        },
        index=pd.MultiIndex.from_product([[day], symbols], names=["trade_date", "symbol"]),
    )
    panels = {
        "roe_stable_8q": pd.DataFrame([[1.0, 1.0, 0.0]], index=[day], columns=symbols),
        "pe_pct_3y": pd.DataFrame([[0.9, 0.5, 0.9]], index=[day], columns=symbols),
        "turnover_low": pd.DataFrame([[0.9, 0.9, 0.9]], index=[day], columns=symbols),
    }
    return get_factory_config("机构抱团"), panels, meta


def test_institution_constraints_exclude_by_raw_factor_threshold() -> None:
    config, panels, meta = _constraint_fixture()
    strategy = ConfigurableStrategy(config, factor_panels=panels, meta=meta)

    result = strategy.filter_universe(date(2025, 1, 2))

    # 票 53 后 pe_pct_3y 不再是硬约束：B（分位 0.5）留在池里，只有 roe 不达标的 C 被淘汰
    assert result.eligible == ["A", "B"]
    assert result.excluded["C"] == "factor:roe_stable_8q"
    signals = strategy.generate_signals(date(2025, 1, 2))
    assert sorted(signal.symbol for signal in signals) == ["A", "B"]


def test_unknown_constraint_factor_is_rejected() -> None:
    data = FACTORY_CONFIGS["机构抱团"]
    payload = dict(data)
    payload["filters"] = dict(data["filters"])
    payload["filters"]["factor_min"] = {"ghost_factor": 1.0}

    errors = validate_strategy_config(payload)
    assert any("未知约束因子" in error for error in errors)
