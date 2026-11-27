"""票 54 测试：量价因子停牌日伪值。

三条判据分开断言，避免「改坏了基本面 PIT 语义」和「靠少算把问题藏起来」：
① 机制复现（整改前出值）② 整改后 NaN（掩码 / 关闭 pad 两条路各一条黄金值）
③ 基本面 carry-forward 仍然出值。体检与新鲜度门禁同批覆盖。
"""

from __future__ import annotations

import json
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quant.factor.diagnostics import PhantomAudit, phantom_values, symbols_with_bars
from quant.factor.engine import FactorData, LocalFactorEngine, mask_missing_bar
from quant.factor.factors.institution import turnover_low
from quant.factor.factors.ma_cross import ma_cross
from quant.factor.factors.momentum import momentum_20
from quant.factor.factors.rps import rps_120
from quant.factor.factors.rsi import rsi_14
from quant.factor.preprocess import apply_preprocess
from quant.factor.registry import FactorSpec
from quant.pipeline.freshness import (
    FreshnessCheck,
    check_and_alert,
    check_factor_phantoms,
    check_freshness,
)
from quant.pipeline.notify import RecordingNotifier

D0 = date(2026, 10, 30)
DAYS = [date(2023, 1, 3) + timedelta(days=i) for i in range(40)]
LAST = DAYS[-1]
SUSPENDED_FROM = 30  # 最后 10 个交易日无 bar（停牌）
LISTED_FROM = 28  # 只有最后 12 个交易日有 bar（新上市）


def _series(start: float, drift: float, zigzag: float = 0.0) -> list[float]:
    """带涨带跌的价格序列：RSI 需要 avg_loss>0，纯涨会退化到 100。"""
    out: list[float] = []
    price = start
    for i in range(len(DAYS)):
        step = drift if i % 2 == 0 else drift - zigzag
        price = max(0.1, price + step)
        out.append(round(price, 4))
    return out


def _bars(closes: dict[str, list[float]], existence: dict[str, list[bool]]) -> pd.DataFrame:
    frame = pd.DataFrame(
        {symbol: values for symbol, values in closes.items()},
        index=DAYS,
        dtype=float,
    )
    for symbol, flags in existence.items():
        for day, present in enumerate(flags):
            if not present:
                frame.iloc[day, frame.columns.get_loc(symbol)] = np.nan
    return frame


def _scenario() -> dict[str, Any]:
    """A/B 全程有 bar，GHOST 停牌 10 日，NEW 只上市 12 日。"""
    symbols = ["AAA", "BBB", "GHOST", "NEW"]
    closes = {
        "AAA": _series(10.0, 0.08, 0.11),
        "BBB": _series(20.0, 0.20, 0.26),
        "GHOST": _series(30.0, 0.05, 0.09),
        "NEW": _series(8.0, 0.03, 0.06),
    }
    existence = {
        "AAA": [True] * len(DAYS),
        "BBB": [True] * len(DAYS),
        "GHOST": [i < SUSPENDED_FROM for i in range(len(DAYS))],
        "NEW": [i >= LISTED_FROM for i in range(len(DAYS))],
    }
    close = _bars(closes, existence)
    # 基本面 PIT 面板：财报未按日更新，停牌日照旧带着上一期的值
    pit = pd.DataFrame(
        {
            "AAA": [0.20] * len(DAYS),
            "BBB": [0.10] * len(DAYS),
            "GHOST": [0.15] * len(DAYS),
            "NEW": [0.30] * len(DAYS),
        },
        index=DAYS,
        dtype=float,
    )
    turnover = pd.DataFrame(
        {
            "AAA": [4.0] * len(DAYS),
            "BBB": [6.0] * len(DAYS),
            "GHOST": [4.0] * len(DAYS),
            "NEW": [2.0] * len(DAYS),
        },
        index=DAYS,
        dtype=float,
    ).where(pd.DataFrame(existence, index=DAYS))
    data = FactorData(
        qfq_close=close,
        raw_close=close,
        turnover_rate=turnover,
        profit_yoy=pit,
    )
    return {"data": data, "close": close, "symbols": symbols}


# ---- ① 机制复现：整改前怎么出值 ----


def test_padded_pct_change_fabricates_suspension_day_value():
    """`pct_change` 默认 pad 会拿停牌前的价格冒充今日——这就是整改前的出值机制。"""
    close = _scenario()["close"]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        legacy = close.pct_change(20)
    fixed = close.pct_change(20, fill_method=None)

    assert pd.notna(legacy.loc[LAST, "GHOST"])  # 停牌 10 日照样有「今日涨幅」
    assert pd.isna(fixed.loc[LAST, "GHOST"])
    assert pd.notna(fixed.loc[LAST, "AAA"])


def test_short_min_periods_rolling_fakes_stale_mean_as_today():
    """`rolling(20, min_periods=5)` 的窗口均值：停牌日也是值（票 51 实测 7 只的由来）。"""
    turnover = _scenario()["data"].turnover_rate
    stale = turnover.rolling(20, min_periods=5).mean()

    assert pd.notna(stale.loc[LAST, "GHOST"])
    assert pd.notna(stale.loc[LAST, "NEW"])  # 上市 12 日：严格窗口会砍掉它


def test_ewm_carries_last_state_through_suspension():
    """`ewm` 跳过 NaN 沿用上一状态：RSI 在停牌日仍是上一日的值。"""
    raw = rsi_14(_scenario()["data"], {"window": 14})
    carried = raw.iloc[SUSPENDED_FROM:]

    assert carried["GHOST"].notna().all()
    assert (carried["GHOST"] == carried["GHOST"].iloc[0]).all()


# ---- ② 整改后：量价类当日无 bar ⇒ NaN ----


def test_momentum_20_is_nan_without_bar():
    out = momentum_20(_scenario()["data"], {"window": 20})

    assert pd.isna(out.loc[LAST, "GHOST"])
    assert pd.notna(out.loc[LAST, "AAA"])


def test_turnover_low_drops_ghost_before_cross_sectional_rank():
    """掩码必须在截面分位之前：否则幽灵样本会把其它标的的分位一起推偏。"""
    data = _scenario()["data"]
    out = turnover_low(data, {"window": 20, "min_periods": 5})
    last = out.iloc[-1]

    assert bool(pd.isna(last["GHOST"]))
    # 幽灵出局后只剩 AAA/BBB/NEW：换手最低的 NEW 取满分，另两家 2/3、1/3
    assert sorted(last.dropna().index) == ["AAA", "BBB", "NEW"]
    assert last["AAA"] == pytest.approx(2 / 3)
    assert last["BBB"] == pytest.approx(1 / 3)
    assert last["NEW"] == pytest.approx(1.0)

    # 反证：窗口均值带上停牌日的陈旧值时，同一批标的的分位被推偏
    stale = data.turnover_rate.rolling(20, min_periods=5).mean().iloc[-1]
    assert stale["GHOST"] == pytest.approx(4.0)
    ranked = stale.rank(pct=True, ascending=False)
    assert ranked["AAA"] == pytest.approx(0.625)
    assert ranked["BBB"] == pytest.approx(0.25)


def _engine_for(spec: FactorSpec) -> LocalFactorEngine:
    return LocalFactorEngine(_RegistryConn({spec.name: spec}))


class _RegistryCursor:
    """只服务 `get_factor_by_name`：类别/参数/预处理由测试自己给。"""

    def __init__(self, conn: _RegistryConn) -> None:
        self.conn = conn
        self._one: tuple[Any, ...] | None = None

    def __enter__(self) -> _RegistryCursor:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        assert "FROM factor_registry WHERE name = %s" in " ".join(sql.split())
        spec = self.conn.specs.get((params or ("",))[0])
        self._one = (
            None
            if spec is None
            else (
                1,
                spec.name,
                spec.category,
                spec.func_name,
                json.dumps(spec.params),
                json.dumps(spec.preprocess),
                spec.version,
                spec.status,
                spec.display_name,
                spec.description,
                json.dumps(spec.metadata, ensure_ascii=False),
            )
        )

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._one


class _RegistryConn:
    def __init__(self, specs: dict[str, FactorSpec]) -> None:
        self.specs = specs

    def cursor(self) -> _RegistryCursor:
        return _RegistryCursor(self)


def test_engine_masks_bar_value_that_the_factor_function_still_produces():
    """rsi_14 的源头没有掩码（ewm 沿用状态），整改在引擎出口：compute 出值、掩码后 NaN。"""
    data = _scenario()["data"]
    engine = _engine_for(
        FactorSpec(
            name="rsi_14",
            category="tech",
            func_name="quant.factor.factors.rsi.rsi_14",
            display_name="14日相对强弱",
            description="定义、计算、数据和判断意义完整的 RSI 说明。",
            params={"window": 14},
            preprocess=[],
        )
    )

    raw = engine.compute("rsi_14", data)
    masked = engine.compute_with_preprocess("rsi_14", data)

    assert pd.notna(raw.loc[LAST, "GHOST"])
    assert pd.isna(masked.loc[LAST, "GHOST"])
    assert pd.notna(masked.loc[LAST, "AAA"])


def test_ghost_never_enters_cross_sectional_preprocess_stats():
    """掩码在 apply_preprocess 之前：有 bar 标的的 zscore 与「压根没有幽灵」完全一致。"""
    data = _scenario()["data"]
    engine = _engine_for(
        FactorSpec(
            name="rsi_14",
            category="tech",
            func_name="quant.factor.factors.rsi.rsi_14",
            display_name="14日相对强弱",
            description="定义、计算、数据和判断意义完整的 RSI 说明。",
            params={"window": 14},
            preprocess=["zscore"],
        )
    )

    out = engine.compute_with_preprocess("rsi_14", data)
    ghost_free = apply_preprocess(
        engine.compute("rsi_14", data).drop(columns=["GHOST"]), ["zscore"], data
    )

    assert out.loc[LAST].dropna().index.tolist() == ["AAA", "BBB"]
    # 停牌窗口内：有 bar 标的的 zscore 与「宇宙里压根没有这个幽灵」逐格相同
    pd.testing.assert_frame_equal(
        out.iloc[SUSPENDED_FROM:][["AAA", "BBB"]],
        ghost_free.iloc[SUSPENDED_FROM:][["AAA", "BBB"]],
    )


def test_fundamental_carry_forward_stays_valued():
    """基本面 PIT 语义不能被改坏：停牌日照旧带着上一期财报值。"""
    data = _scenario()["data"]
    engine = _engine_for(
        FactorSpec(
            name="profit_yoy",
            category="fund",
            func_name="quant.factor.factors.profit_yoy.profit_yoy",
            display_name="净利润同比增长率",
            description="定义、计算、数据和判断意义完整的利润增长说明。",
            params={},
            preprocess=[],
        )
    )

    out = engine.compute_with_preprocess("profit_yoy", data)

    assert out.loc[LAST, "GHOST"] == pytest.approx(0.15)
    assert out.notna().all().all()


def test_mask_helper_keeps_cells_with_bars():
    """黄金值（掩码路）：只砍无 bar 的格子，有 bar 的一格不少。"""
    values = pd.DataFrame({"AAA": [1.0], "GHOST": [2.0]}, index=[LAST])
    reference = pd.DataFrame({"AAA": [10.0], "GHOST": [np.nan]}, index=[LAST])

    out = mask_missing_bar(values, reference)

    assert out.loc[LAST, "AAA"] == 1.0
    assert bool(pd.isna(out.loc[LAST, "GHOST"]))
    assert mask_missing_bar(values, pd.DataFrame()).equals(values)
    assert mask_missing_bar(values, None).equals(values)


def test_golden_value_strict_window_route_drops_thin_history():
    """黄金值（`min_periods=window` 路）：满 20 根 bar 才有值，19 根为 NaN。

    这条路的代价是砍掉上市初期样本——实测每因子每天 380 只左右（票 51/本票存证），
    所以出厂量价因子选掩码而不是收紧 min_periods。
    """
    flat = {symbol: [10.0] * len(DAYS) for symbol in ("AAA", "NEW")}
    existence = {
        "AAA": [True] * len(DAYS),
        "NEW": [i >= len(DAYS) - 20 for i in range(len(DAYS))],
    }
    close = _bars(flat, existence)
    data = FactorData(qfq_close=close, raw_close=close)

    out = ma_cross(data, {"short_window": 5, "long_window": 20})

    # NEW 恰好满窗：MA5 == MA20 == 10 ⇒ 0
    assert out.loc[DAYS[-1], "NEW"] == pytest.approx(0.0)
    assert bool(pd.isna(out.loc[DAYS[-2], "NEW"]))  # 差一根 bar ⇒ 严格窗口给 NaN
    assert pd.notna(out.loc[DAYS[-1], "AAA"])


def test_rps_percentile_is_not_shifted_by_padded_ghost():
    """关闭 pad 后幽灵不进截面分位：AAA/BBB 的百分位与「宇宙里没有幽灵」一致。"""
    data = _scenario()["data"]
    with_ghost = rps_120(data, {"window": 5})
    clean = FactorData(
        qfq_close=data.qfq_close.drop(columns=["GHOST"]),
        raw_close=data.raw_close.drop(columns=["GHOST"]),
    )
    without_ghost = rps_120(clean, {"window": 5})

    assert pd.isna(with_ghost.loc[LAST, "GHOST"])
    for symbol in ("AAA", "BBB"):
        assert with_ghost.loc[LAST, symbol] == pytest.approx(without_ghost.loc[LAST, symbol])

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        shifted = data.qfq_close.pct_change(5).rank(axis=1, pct=True)
    assert shifted.loc[LAST, "AAA"] != pytest.approx(without_ghost.loc[LAST, "AAA"])


# ---- ③ 体检：逐因子「有值但当日无 bar」 ----


def _write_daily(tmp_path: Path, symbol: str, days: list[date]) -> None:
    path = tmp_path / "daily" / f"year={days[0].year}" / f"symbol={symbol}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"date": pd.to_datetime(days), "close": [1.0] * len(days)}).to_parquet(
        path, index=False
    )


def _write_factor(tmp_path: Path, name: str, symbols: list[str], day: date = D0) -> None:
    path = tmp_path / "factors" / name / f"date={day.isoformat()}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {"date": [day] * len(symbols), "symbol": symbols, "value": [1.0] * len(symbols)}
    ).to_parquet(path, index=False)


@pytest.fixture
def audit_dir(tmp_path: Path) -> Path:
    _write_daily(tmp_path, "AAA", [D0])
    _write_daily(tmp_path, "BBB", [D0])
    _write_daily(tmp_path, "GHOST", [D0 - timedelta(days=10)])
    return tmp_path


def test_symbols_with_bars_reads_year_partition(audit_dir: Path):
    assert symbols_with_bars(audit_dir, D0) == {"AAA", "BBB"}
    assert symbols_with_bars(audit_dir, D0 - timedelta(days=10)) == {"GHOST"}
    assert symbols_with_bars(audit_dir, date(2020, 1, 2)) == set()


def test_phantom_values_groups_by_category_and_flags_only_tech(audit_dir: Path):
    _write_factor(audit_dir, "momentum_20", ["AAA", "BBB", "GHOST"])
    _write_factor(audit_dir, "profit_yoy", ["AAA", "BBB", "GHOST"])

    audit = phantom_values(
        audit_dir,
        D0,
        categories={"momentum_20": "tech", "profit_yoy": "fund"},
    )

    assert isinstance(audit, PhantomAudit)
    assert audit.bars == 2
    by_factor = {row.factor: row for row in audit.rows}
    assert by_factor["momentum_20"].phantom == 1
    assert by_factor["momentum_20"].defect is True
    assert by_factor["momentum_20"].ratio == pytest.approx(1 / 3)
    assert by_factor["momentum_20"].sample == ["GHOST"]
    assert by_factor["profit_yoy"].phantom == 1
    assert by_factor["profit_yoy"].defect is False
    assert [row.factor for row in audit.defects] == ["momentum_20"]
    assert [row.factor for row in audit.reported] == ["profit_yoy"]
    assert audit.describe() and audit.to_dict()["trade_date"] == "2026-10-30"


def test_phantom_values_skips_factors_without_partition(audit_dir: Path):
    _write_factor(audit_dir, "momentum_20", ["AAA"])

    audit = phantom_values(audit_dir, D0, categories={"momentum_20": "tech", "pb": "fund"})

    assert [row.factor for row in audit.rows] == ["momentum_20"]
    assert audit.defects == []


# ---- ④ 体检进新鲜度（票 33 框架，不新建告警通道） ----


class _CategoryConn:
    """只回答票 54 相关查询：active 因子的名字+类别，外加一份恒干净的事件台账。"""

    def __init__(
        self,
        categories: dict[str, str],
        event_counts: list[tuple[str, int]] | None = None,
    ) -> None:
        self.categories = categories
        self.event_counts = event_counts if event_counts is not None else []

    def cursor(self) -> _CategoryCursor:
        return _CategoryCursor(self)


class _CategoryCursor:
    def __init__(self, conn: _CategoryConn) -> None:
        self.conn = conn
        self._rows: list[Any] = []
        self.sql = ""

    def __enter__(self) -> _CategoryCursor:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        self.sql = sql
        if "factor_registry" in sql:
            assert "category" in sql
            self._rows = sorted(self.conn.categories.items())
            return
        if "max(ex_date)" in sql:
            # 票 58：台账只剩一个供应商源 = 缺源，门禁要失败。替身必须是健康的两源台账。
            self._rows = [("akshare", D0, 5), ("baostock", D0, 4)]
            return
        if "DISTINCT symbol FROM corporate_event_source" in sql:
            self._rows = []
            return
        if "corporate_event_attempt" in sql or "corporate_event_ruling" in sql:
            # 票 59 的覆盖分桶读这两张表判「抓过没抓过 / 裁决过没裁决过」。这里答"没有"，
            # 因为本用例的宇宙标的靠 `corporate_event` 有行就足以归入「有事件」桶；
            # 若哪天用例的宇宙标的零事件，这份替身必须改成给出 `empty` 尝试行而不是空。
            self._rows = []
            return
        if "FROM corporate_event " in sql:
            self._rows = self.conn.event_counts
            return
        if "trade_calendar" in sql:
            self._rows = []
            return
        raise AssertionError(f"未预期的查询：{sql}")

    def fetchall(self) -> list[Any]:
        return self._rows

    def fetchone(self) -> Any:
        if "trade_calendar" in self.sql:
            return (None,)
        raise AssertionError(f"未预期的查询：{self.sql}")


def _phantom_check(conn: _CategoryConn, data_dir: Path, day: date = D0) -> FreshnessCheck:
    return check_factor_phantoms(conn, data_dir, day)


def test_freshness_fails_when_tech_phantom_present(audit_dir: Path):
    _write_factor(audit_dir, "momentum_20", ["AAA", "BBB", "GHOST"])
    _write_factor(audit_dir, "profit_yoy", ["AAA", "GHOST"])

    check = _phantom_check(_CategoryConn({"momentum_20": "tech", "profit_yoy": "fund"}), audit_dir)

    assert check.ok is False
    assert "momentum_20" in check.detail
    assert "profit_yoy" in check.detail  # 非量价类只报告，出现在明细里
    assert "1 个量价因子" in check.detail


def test_freshness_passes_when_tech_is_clean(audit_dir: Path):
    _write_factor(audit_dir, "momentum_20", ["AAA", "BBB"])
    _write_factor(audit_dir, "profit_yoy", ["AAA", "GHOST"])

    check = _phantom_check(_CategoryConn({"momentum_20": "tech", "profit_yoy": "fund"}), audit_dir)

    assert check.ok is True
    # 计数口径只按量价类，基本面类的 carry-forward 另列为「只报告」
    assert "1 个量价因子当日幽灵值为 0" in check.detail
    assert "profit_yoy[1]" in check.detail


def test_freshness_without_daily_partition_is_not_a_pass(audit_dir: Path):
    """没 bar 就没法判定——未验证不等于通过。"""
    _write_factor(audit_dir, "momentum_20", ["AAA"])

    check = _phantom_check(_CategoryConn({"momentum_20": "tech"}), audit_dir, date(2021, 5, 6))

    assert check.ok is False
    assert "无法判定" in check.detail


def test_freshness_reports_no_active_factors(audit_dir: Path):
    assert _phantom_check(_CategoryConn({}), audit_dir).ok is True


def test_check_freshness_carries_phantom_item_into_the_alert(audit_dir: Path):
    """幽灵值告警复用票 33 的新鲜度通道：一条消息、同一个 webhook。"""
    _write_factor(audit_dir, "momentum_20", ["AAA", "BBB", "GHOST"])
    notifier = RecordingNotifier()

    report = check_and_alert(
        _CategoryConn({"momentum_20": "tech"}, event_counts=[("AAA", 2)]),
        audit_dir,
        D0,
        notifier=notifier,
        webhook="https://hook/freshness",
        factor_names=["momentum_20"],
        strategy_ids=[],
        # 日线只统计前两个分区（都有当日 bar），让失败项只剩幽灵值
        max_files=2,
        event_universe=["AAA"],
        now=datetime(2026, 10, 30, 16, 30),
    )

    assert "phantoms" in [check.name for check in report.checks]
    assert report.ok is False
    assert report.failures == ["phantoms"]
    assert report.alerted is True
    assert len(notifier.messages) == 1
    webhook, text = notifier.messages[0]
    assert webhook == "https://hook/freshness"
    assert "phantoms" in text and "momentum_20" in text


def test_check_freshness_all_green_when_phantoms_zero(audit_dir: Path):
    _write_factor(audit_dir, "momentum_20", ["AAA", "BBB"])

    report = check_freshness(
        _CategoryConn({"momentum_20": "tech"}, event_counts=[("AAA", 2)]),
        audit_dir,
        D0,
        factor_names=["momentum_20"],
        strategy_ids=[],
        max_files=2,
        event_universe=["AAA"],
    )

    assert [check.name for check in report.checks] == [
        "daily",
        "factors",
        "signals",
        "phantoms",
        "events_lag",
        "events_conflicts",
        "events_coverage",
        "events_gap_scan",
    ]
    assert report.ok is True
