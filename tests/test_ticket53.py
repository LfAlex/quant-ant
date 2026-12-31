"""票 53 测试：阈值可满足性体检 + 安装/激活门禁。

三种 0 必须在报告字段上可分辨：
`data_unavailable`（整列无值——票 52 的跳过分支——或全市场可判定样本不足 1%，宽度太薄）、
`threshold_infeasible`（阈值组合全市场无交集 ⇒ 配置写死）、`market_state`（全市场可满足，
只是当日候选无交集）；外加 `not_measured`（没有截面数据 ⇒ 未测量 ≠ 通过）。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from psycopg.connection import Connection

from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.strategy.config import StrategyConfig, load_strategy_config
from quant.strategy.factory import factory_configs, get_factory_config, install_factory_configs
from quant.strategy.feasibility import (
    VERDICT_DATA,
    VERDICT_INFEASIBLE,
    VERDICT_MARKET,
    VERDICT_NOT_MEASURED,
    VERDICT_OK,
    ConstraintCheck,
    FeasibilityReport,
    ThresholdInfeasible,
    assess_threshold_feasibility,
    constraint_specs,
    coverage_floor,
    measure_window,
    refine_with_window,
    require_feasible,
    sweep_threshold_feasibility,
)
from quant.strategy.store import save_strategy_config, set_strategy_status

TRADE_DATE = date(2026, 10, 30)
SYMBOLS = ["S1", "S2", "S3", "S4"]

# 用已注册因子名（配置校验要求注册）：S1 满足前两条、S2 满足后两条 ⇒ 三条同时成立为空
ROE, PE, TO = "roe_stable_8q", "pe_pct_3y", "turnover_low"
VALUE = {
    ROE: {"S1": 1.0, "S2": 0.0, "S3": 0.0, "S4": 0.0},
    PE: {"S1": 1.0, "S2": 1.0, "S3": 0.0, "S4": 0.0},
    TO: {"S1": 0.0, "S2": 1.0, "S3": 1.0, "S4": 0.0},
}
INDEX = pd.Index(SYMBOLS, name="symbol")


def mock_conn() -> tuple[Any, Any]:
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


def make_meta_day(size: int | None = None, **overrides) -> pd.DataFrame:
    symbols = SYMBOLS if size is None else [f"W{i:04d}" for i in range(size)]
    count = len(symbols)
    row = {
        "board": ["主板"] * count,
        "industry": ["电子"] * count,
        "is_st": [False] * count,
        "tradestatus": [1] * count,
        "limit_up": [False] * count,
        "limit_down": [False] * count,
        "circ_mv": [100.0] * count,
        "roe": [0.2] * count,
        "debt_ratio": [0.4] * count,
    }
    row.update(overrides)
    return pd.DataFrame(row, index=pd.Index(symbols, name="symbol"))


def make_factor_day(names: Any = (ROE, PE, TO)) -> dict[str, pd.Series]:
    return {name: pd.Series(VALUE[name]).reindex(INDEX) for name in names}


def zeros(names: Any = (ROE, PE, TO)) -> dict[str, pd.Series]:
    return {name: pd.Series([0.0] * len(SYMBOLS), index=INDEX) for name in names}


def all_nan(names: Any = (ROE, PE, TO)) -> dict[str, pd.Series]:
    return {name: pd.Series([float("nan")] * len(SYMBOLS), index=INDEX) for name in names}


def make_config(factor_min: dict[str, float] | None = None, **filters) -> StrategyConfig:
    data = {
        "name": "阈值体检测试",
        "factors": [{"name": ROE, "weight": 1.0}],
        "filters": {"factor_min": factor_min or {}},
        "selection": {"top_n": 5},
    }
    data["filters"].update(filters)
    return load_strategy_config(data)


def assess(
    config: StrategyConfig,
    meta: pd.DataFrame | None = None,
    factor_day: dict[str, pd.Series] | None = None,
) -> FeasibilityReport:
    return assess_threshold_feasibility(
        config,
        make_meta_day() if meta is None else meta,
        make_factor_day() if factor_day is None else factor_day,
        trade_date=TRADE_DATE,
    )


def report_of(verdict: str, name: str = "阈值体检测试") -> FeasibilityReport:
    return FeasibilityReport(
        config_name=name,
        trade_date=TRADE_DATE,
        verdict=verdict,
        universe=4,
        candidates=4,
        final=0 if verdict == VERDICT_INFEASIBLE else 1,
        market_intersection=0 if verdict == VERDICT_INFEASIBLE else 1,
        reasons=(f"注入的 {verdict}",),
    )


def fake_gate(verdict: str):
    return lambda config, trade_date: report_of(verdict, config.name)


def inserts_of(cursor: Any) -> list[Any]:
    return [
        call
        for call in cursor.execute.call_args_list
        if isinstance(call.args[0], str) and "INSERT INTO strategy_config" in call.args[0]
    ]


# ---- 验收 3：三种 0 在报告字段上可分辨 ----


def test_threshold_combination_with_no_market_intersection_is_infeasible() -> None:
    config = make_config({ROE: 1.0, PE: 0.6, TO: 0.4})
    report = assess(config)

    assert report.verdict == VERDICT_INFEASIBLE
    assert report.final == 0
    assert report.market_intersection == 0
    # 每条单独都满足得了（不是数据问题），组合起来没有任何标的
    assert [item.market_satisfy for item in report.constraints] == [1, 2, 2]
    assert all(item.judgeable for item in report.constraints)
    assert report.pairwise[f"{ROE}>=1∩{PE}>=0.6"] == 1
    assert report.pairwise[f"{ROE}>=1∩{TO}>=0.4"] == 0
    assert "出不了榜" in report.reasons[0]


def test_feasible_combination_passes_and_counts_pool() -> None:
    config = make_config({ROE: 1.0, PE: 0.6})
    report = assess(config)

    assert report.verdict == VERDICT_OK
    assert report.final == 1
    assert report.candidates == 4
    assert report.market_intersection == 1


def test_all_nan_factor_column_is_data_unavailable_not_config_error() -> None:
    config = make_config({ROE: 1.0, PE: 0.6, TO: 0.4})
    report = assess(config, factor_day=all_nan())

    assert report.verdict == VERDICT_DATA
    # 阈值形同不存在：榜单宽度等于候选池，不能算体检通过
    assert report.final == report.candidates == 4
    assert not any(item.judgeable for item in report.constraints)
    assert set(report.unavailable) == {f"factor:{ROE}", f"factor:{PE}", f"factor:{TO}"}
    assert "先修数据" in report.reasons[0]


def test_market_coverage_floor_is_one_percent() -> None:
    assert coverage_floor(5569) == 56
    assert coverage_floor(50) == 1
    assert coverage_floor(4) == 1


def test_thin_market_coverage_is_data_unavailable_not_infeasible() -> None:
    # 全市场只有 2 只有因子值：交集 0 说的是面板宽度（票 51），不是配置写死
    config = make_config({ROE: 1.0})
    meta = make_meta_day(size=1000)
    values = pd.Series(float("nan"), index=meta.index)
    values.iloc[:2] = 0.0

    report = assess(config, meta=meta, factor_day={ROE: values})

    assert report.verdict == VERDICT_DATA
    assert report.market_intersection == 0
    assert "面板太薄" in report.reasons[0]
    # 门禁只否决「配置写死」，宽度问题放行去修数据
    assert require_feasible([report], action="安装")[0].verdict == VERDICT_DATA


def test_thin_window_days_do_not_support_market_feasibility() -> None:
    dates = window_dates(12)
    config = make_config({ROE: 1.0})
    meta = make_multi_day(dates, size=1000)
    frame = pd.DataFrame(float("nan"), index=dates, columns=make_meta_day(size=1000).index)
    frame.iloc[:, :2] = 0.0

    stats = measure_window(config, meta, {ROE: frame}, dates)

    assert stats.days_checked == 12
    assert stats.days_market_feasible == 0
    assert stats.days_with_candidates == 0


def test_market_state_when_only_candidate_pool_narrowed() -> None:
    # ROE/PE 全市场有 S1 同时满足，但 mktcap 把 S1 筛掉 ⇒ 收窄/行情，不是配置写死
    meta = make_meta_day(circ_mv=[10.0, 100.0, 100.0, 100.0])
    config = make_config({ROE: 1.0, PE: 0.6}, mktcap=[50, 8000])
    report = assess(config, meta=meta)

    assert report.verdict == VERDICT_MARKET
    assert report.final == 0
    assert report.market_intersection == 1
    assert report.excluded == {"mktcap": 1}


def test_missing_cross_section_is_not_measured() -> None:
    config = make_config({ROE: 1.0})
    report = assess_threshold_feasibility(config, pd.DataFrame(), {}, trade_date=TRADE_DATE)

    assert report.verdict == VERDICT_NOT_MEASURED
    assert report.measured is False
    assert report.market_intersection is None
    assert set(report.missing_inputs) == {ROE}


# ---- 验收 2：安装/激活门禁只拦「不可满足」 ----


def test_require_feasible_blocks_only_infeasible() -> None:
    blocked = [report_of(VERDICT_MARKET), report_of(VERDICT_INFEASIBLE, "机构抱团")]
    with pytest.raises(ThresholdInfeasible) as caught:
        require_feasible(blocked, action="激活")

    assert "机构抱团" in str(caught.value)
    assert [error.config_name for error in caught.value.reports] == ["机构抱团"]
    assert caught.value.to_dict()[0]["verdict"] == VERDICT_INFEASIBLE

    # 未测量/不可判定只留痕：缺数据不能当成「配置无效」，也不能冒充体检通过
    assert require_feasible(
        [report_of(VERDICT_NOT_MEASURED), report_of(VERDICT_DATA)], action="激活"
    )


def test_install_factory_configs_refuses_to_write_when_infeasible() -> None:
    conn, cursor = mock_conn()
    cursor.fetchone.return_value = None

    with pytest.raises(ThresholdInfeasible):
        install_factory_configs(conn, feasibility=fake_gate(VERDICT_INFEASIBLE))

    assert inserts_of(cursor) == []


def test_install_factory_configs_passes_when_feasible() -> None:
    conn, cursor = mock_conn()
    cursor.fetchone.return_value = None

    saved = install_factory_configs(conn, feasibility=fake_gate(VERDICT_OK))

    assert len(saved) == len(factory_configs())
    assert all(item.created for item in saved)
    assert len(inserts_of(cursor)) == len(factory_configs())


def test_draft_install_is_not_gated() -> None:
    conn, cursor = mock_conn()
    cursor.fetchone.return_value = None
    calls: list[str] = []

    def gate(config, trade_date):
        calls.append(config.name)
        return report_of(VERDICT_INFEASIBLE, config.name)

    saved = install_factory_configs(conn, status="draft", feasibility=gate)

    assert calls == []
    assert len(saved) == len(factory_configs())


def test_set_strategy_status_refuses_activation_of_infeasible_config() -> None:
    config = get_factory_config("机构抱团")
    conn, cursor = mock_conn()
    cursor.fetchone.return_value = (
        18,
        config.name,
        2,
        config.to_dict(),
        {"config_hash": config.config_hash},
        "draft",
    )
    cursor.rowcount = 1

    with pytest.raises(ThresholdInfeasible):
        set_strategy_status(conn, 18, "active", feasibility=fake_gate(VERDICT_INFEASIBLE))

    updates = [
        call
        for call in cursor.execute.call_args_list
        if isinstance(call.args[0], str) and "UPDATE strategy_config" in call.args[0]
    ]
    assert updates == []

    assert set_strategy_status(conn, 18, "draft") is True


def test_set_strategy_status_without_gate_is_unchanged() -> None:
    conn, cursor = mock_conn()
    cursor.rowcount = 1

    assert set_strategy_status(conn, 18, "active") is True


def test_api_returns_400_with_reports_when_infeasible() -> None:
    class GatedRepo:
        def create_strategy(self, data, status="draft", owner_id=None):
            raise ThresholdInfeasible("阈值组合在全市场无交集", [report_of(VERDICT_INFEASIBLE)])

    client = TestClient(create_app(GatedRepo()))  # type: ignore[arg-type]
    response = client.post(
        "/api/strategies",
        params={"status": "active"},
        json={
            "name": "阈值体检测试",
            "factors": [{"name": ROE, "weight": 1.0}],
            "filters": {},
            "selection": {"top_n": 5},
        },
    )

    assert response.status_code == 400
    body = response.json()
    assert body["reports"][0]["verdict"] == VERDICT_INFEASIBLE
    assert "全市场无交集" in body["detail"]


def test_repository_status_route_uses_gate_without_creating_version() -> None:
    config = get_factory_config("机构抱团")
    row = (
        18,
        config.name,
        2,
        config.to_dict(),
        {"config_hash": config.config_hash},
        "draft",
    )
    conn, cursor = mock_conn()
    cursor.fetchone.return_value = row
    cursor.rowcount = 1
    repo = PgRepository(connect_fn=lambda: conn)
    repo._feasibility_gate = (  # type: ignore[method-assign]
        lambda conn: fake_gate(VERDICT_INFEASIBLE)
    )

    with pytest.raises(ThresholdInfeasible):
        repo.update_strategy_status(18, "active")

    updates = [
        call
        for call in cursor.execute.call_args_list
        if isinstance(call.args[0], str) and "UPDATE strategy_config" in call.args[0]
    ]
    assert updates == []
    conn.rollback.assert_called_once()

    conn, cursor = mock_conn()
    retired_row = (*row[:-1], "retired")
    cursor.fetchone.side_effect = [row, retired_row, (None,)]
    cursor.rowcount = 1
    repo = PgRepository(connect_fn=lambda: conn)

    def unexpected_gate(conn):
        raise AssertionError("停用不应触发激活门禁")

    repo._feasibility_gate = unexpected_gate  # type: ignore[method-assign]
    updated = repo.update_strategy_status(18, "retired")

    assert updated["status"] == "retired"
    assert updated["version"] == 2
    conn.commit.assert_called_once()


# ---- 验收 4/6：不可满足 → 另存新版本并留血缘 ----


def test_revised_threshold_saves_as_new_version_with_derived_from() -> None:
    fixed = get_factory_config("机构抱团")
    stale = fixed.to_dict()
    stale["filters"]["factor_min"] = {ROE: 1.0, PE: 0.6, TO: 0.4}

    conn, cursor = mock_conn()
    cursor.fetchone.side_effect = [(18, 2, stale, "manual", None, None), (25,)]

    saved = save_strategy_config(
        conn,
        fixed,
        data_snapshot_date=TRADE_DATE,
        extra_lineage={"derived_from": 18},
    )

    assert saved.created is True
    assert saved.version == 3
    assert saved.strategy_id == 25
    insert = inserts_of(cursor)[0]
    stored_config = json.loads(insert.args[1][2])
    lineage = json.loads(insert.args[1][3])
    assert stored_config["filters"]["factor_min"] == {ROE: 1.0, TO: 0.4}
    assert lineage["derived_from"] == 18
    # 打分权重不动：pe_pct_3y 退出硬约束，但仍是 0.35 权重的打分因子
    assert lineage["params"]["weights"][PE] == pytest.approx(0.35)


# ---- 回看窗复核：不误杀形态类配置，也不放过常空配置 ----


def make_multi_day(dates: list[date], size: int | None = None) -> pd.DataFrame:
    frames = []
    for trade_day in dates:
        day = make_meta_day(size=size).assign(trade_date=trade_day)
        frames.append(day.set_index("trade_date", append=True).swaplevel())
    return pd.concat(frames).sort_index()


def make_frame(dates: list[date], hits: dict[date, list[str]]) -> pd.DataFrame:
    rows = {
        trade_day: {symbol: 1.0 if symbol in hits.get(trade_day, []) else 0.0 for symbol in SYMBOLS}
        for trade_day in dates
    }
    return pd.DataFrame.from_dict(rows, orient="index")


def window_dates(count: int) -> list[date]:
    return [TRADE_DATE - timedelta(days=3 * k) for k in range(count)][::-1]


def test_window_review_rescues_rare_pattern_factor() -> None:
    dates = window_dates(20)
    config = make_config({ROE: 1.0})
    # 最后一天没有形态，前面 19 天有 ⇒ 行情状态，不是配置写死
    frames = {ROE: make_frame(dates, {day: ["S2"] for day in dates[:-1]})}
    report = assess(config, factor_day=zeros((ROE,)))
    assert report.verdict == VERDICT_INFEASIBLE

    refined = refine_with_window(
        report,
        measure_window(config, make_multi_day(dates), frames, dates),
    )

    assert refined.verdict == VERDICT_MARKET
    assert refined.window is not None
    assert refined.window["days_with_candidates"] == 19
    assert "不是配置写死" in refined.reasons[0]


def test_window_review_keeps_never_satisfiable_config_infeasible() -> None:
    dates = window_dates(20)
    config = make_config({ROE: 1.0, TO: 0.6})
    frames = {
        ROE: make_frame(dates, {}),
        TO: make_frame(dates, {day: ["S1", "S2"] for day in dates}),
    }
    report = assess(config, factor_day=zeros())

    refined = refine_with_window(
        report,
        measure_window(config, make_multi_day(dates), frames, dates),
    )

    assert refined.verdict == VERDICT_INFEASIBLE
    assert refined.window is not None
    assert refined.window["days_with_candidates"] == 0
    assert refined.window["days_market_feasible"] == 0
    assert "作为每日榜单等于常空" in refined.reasons[-1]


def test_window_too_short_is_unjudgeable_not_pass() -> None:
    dates = window_dates(2)
    config = make_config({ROE: 1.0})
    report = assess(config, factor_day=zeros((ROE,)))

    refined = refine_with_window(
        report,
        measure_window(config, make_multi_day(dates), {ROE: make_frame(dates, {})}, dates),
    )

    assert refined.verdict == VERDICT_DATA
    assert refined.window is not None
    assert refined.window["days_checked"] == 2


def test_days_without_any_factor_value_do_not_count_as_list() -> None:
    # 因子当日整列无值 ⇒ 阈值形同不存在，这种日子不能算「能出榜」
    dates = window_dates(15)
    config = make_config({ROE: 1.0})
    frame = pd.DataFrame(float("nan"), index=dates, columns=SYMBOLS)

    stats = measure_window(config, make_multi_day(dates), {ROE: frame}, dates)

    assert stats.days_checked == 15
    assert stats.days_with_candidates == 0
    assert stats.days_market_feasible == 0


def test_sweep_surfaces_reachable_combinations() -> None:
    config = make_config({ROE: 1.0, PE: 0.6, TO: 0.4})
    rows = sweep_threshold_feasibility(config, make_meta_day(), make_factor_day(), top=20)

    assert rows
    assert [row["pool"] for row in rows] == sorted((row["pool"] for row in rows), reverse=True)
    assert any(row["pool"] > 0 for row in rows)
    assert {"constraints", "market", "pool"} <= set(rows[0])


def test_constraint_specs_covers_min_and_max() -> None:
    config = make_config({ROE: 1.0}, factor_max={PE: 0.5})

    assert constraint_specs(config) == [(ROE, ">=", 1.0), (PE, "<=", 0.5)]


def test_report_to_dict_carries_verdict_window_and_constraints() -> None:
    payload = assess(make_config({ROE: 1.0, PE: 0.6, TO: 0.4})).to_dict()

    assert payload["verdict"] == VERDICT_INFEASIBLE
    assert payload["trade_date"] == "2026-10-30"
    assert payload["window"] is None
    assert {item["factor"] for item in payload["constraints"]} == {ROE, PE, TO}
    assert payload["pairwise"]


def test_constraint_check_label_and_dict() -> None:
    item = ConstraintCheck(ROE, ">=", 1.0, True, 1, 1, 1, 1, 4, 4)

    assert item.label() == f"{ROE}>=1"
    assert item.to_dict()["judgeable"] is True
