"""票 56 测试：换手率单一定义、双源换算、自洽审计、两阶段修复、主链路门禁。

这里守的是一条口径不变量：日线 `turnover_rate` 只能是 [0, 1] 的小数。
破了它，`circ_mv = amount / turnover_rate` 静默差 100 倍，市值过滤会无理由淘汰标的。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.akshare_adapter import _normalize_daily as ak_normalize
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.ingestion.baostock_adapter import _normalize_daily as bs_normalize
from quant.data.ingestion.base import check_turnover_fraction
from quant.data.store import store_daily
from quant.data.turnover_audit import (
    YearStats,
    audit_year_frame,
    find_ceiling_violations,
    repair_targets,
    summarize,
)
from quant.data.turnover_repair import (
    refetch_symbols,
    repair_fraction_ceiling,
    repair_partition,
    verify_stored_units,
    verify_symbols_units,
)
from quant.pipeline.daily import PipelineSettings


def _bars(turnover: list[float]) -> pd.DataFrame:
    days = len(turnover)
    return pd.DataFrame(
        {
            "date": [date(2026, 10, i + 1) for i in range(days)],
            "symbol": ["600519.SH"] * days,
            "open": [10.0] * days,
            "high": [11.0] * days,
            "low": [9.0] * days,
            "close": [10.0] * days,
            "volume": [1000] * days,
            "amount": [1e7] * days,
            "turnover_rate": turnover,
        }
    )


# ---- 口径守卫 ----


def test_check_turnover_fraction_passes_fraction():
    out = check_turnover_fraction(pd.Series([0.0096, 0.5, 1.0]), source="akshare", symbol="X")
    assert out.tolist() == [0.0096, 0.5, 1.0]


def test_check_turnover_fraction_raises_on_percent():
    with pytest.raises(ValueError, match="小数口径"):
        check_turnover_fraction(pd.Series([0.0096, 9.6]), source="baostock", symbol="000001.SZ")


def test_check_turnover_fraction_raises_on_negative():
    """负换手不存在：越界就炸，不能写进库。"""
    with pytest.raises(ValueError, match="越界"):
        check_turnover_fraction(pd.Series([-0.01]), source="akshare", symbol="X")


def test_akshare_normalize_keeps_fraction_unchanged():
    raw = pd.DataFrame(
        {
            "date": ["2026-10-01", "2026-10-02"],
            "open": [10.0, 10.0],
            "high": [11.0, 11.0],
            "low": [9.0, 9.0],
            "close": [10.5, 10.6],
            "volume": [100000, 200000],
            "amount": [1e6, 2e6],
            "turnover": [0.0096, 0.0102],
        }
    )
    out = ak_normalize(raw, "600519.SH")
    assert out["turnover_rate"].tolist() == [0.0096, 0.0102]


def test_fraction_guard_only_catches_above_one():
    """0.96（真 0.96% 写成百分比）落在 [0,1] 内，守卫判不出来——那是审计的活。

    写这条测试是为了不把「守卫没报」误读成「口径没问题」。
    """
    kept = check_turnover_fraction(pd.Series([0.96]), source="akshare", symbol="X")
    assert kept.tolist() == [0.96]


def test_akshare_normalize_rejects_percent_source():
    """万一新浪哪天改口径，守在这里而不是写进库。"""
    raw = pd.DataFrame(
        {
            "date": ["2026-10-01"],
            "open": [10.0],
            "high": [11.0],
            "low": [9.0],
            "close": [10.5],
            "volume": [100000],
            "amount": [1e6],
            "turnover": [9.6],
        }
    )
    with pytest.raises(ValueError, match="akshare"):
        ak_normalize(raw, "600519.SH")


def test_baostock_normalize_converts_then_guards():
    """换算后仍越界 = 源给了离谱值，必须报错而不是落库。"""
    raw = pd.DataFrame(
        {
            "date": ["2026-10-01", "2026-10-02"],
            "code": ["sh.600519", "sh.600519"],
            "open": ["10.0", "10.0"],
            "high": ["11.0", "11.0"],
            "low": ["9.0", "9.0"],
            "close": ["10.5", "10.6"],
            "volume": ["100000", "200000"],
            "amount": ["1e6", "2e6"],
            "turn": ["0.96", "250"],  # 250% ÷100 仍越界
            "pctChg": ["1", "2"],
            "tradestatus": ["1", "1"],
            "isST": ["0", "0"],
        }
    )
    with pytest.raises(ValueError, match="baostock"):
        bs_normalize(raw, "600519.SH")


# ---- 审计判据 ----


def test_audit_year_frame_counts_ceiling_and_within_year_outliers():
    """同一只票一年里反算股本跳 100 倍 = 单位破，不是行情。"""
    days = pd.date_range("2026-01-01", periods=30, freq="D").date
    frame = pd.DataFrame(
        {
            "date": list(days),
            "close": [10.0] * 30,
            "amount": [1e8] * 30,
            "turnover_rate": [0.02] * 29 + [2.0],
        }
    )
    stats = audit_year_frame("000001.SZ", 2026, frame)
    assert stats.rows_over_ceiling == 1
    assert stats.rows_outlier == 1


def test_summarize_flags_cross_year_block():
    """某一年整块歪：与该标的其余年份对照可判。"""
    stats = [
        YearStats("000564.SZ", 2022, 240, 0.03, 0.4, 0, 0, 150.0),
        YearStats("000564.SZ", 2023, 240, 0.03, 0.4, 0, 0, 4.4),
        YearStats("000564.SZ", 2024, 240, 0.03, 0.4, 0, 0, 4.5),
        YearStats("000564.SZ", 2025, 240, 0.03, 0.4, 0, 0, 4.3),
    ]
    audit = summarize(stats)
    assert audit.year_blocks_flagged == 1
    assert audit.flagged[0]["year"] == 2022
    assert audit.flagged[0]["ratio"] > 30
    assert audit.year_block_symbols == ["000564.SZ"]
    assert audit.needs_refetch_symbols == {"000564.SZ"}


def test_year_block_symbol_enters_repair_targets():
    """整年齐步走的标的：年内零离群、中位也正常，只有跨年对照看得出——必须进重抓名单。

    阶段 B 首跑漏了这类（候选规则只看 >1 行 / 年内离群 / 绝对区间），实测 399 个歪块
    里 275 只标的因此没被重抓（票 56）。
    """
    stats = [
        YearStats(
            "002130.SZ", 2007, 240, 0.03, 0.4, 0, 0, 0.14, date(2007, 1, 4), date(2007, 12, 28)
        ),
        YearStats(
            "002130.SZ", 2008, 240, 0.03, 0.4, 0, 0, 9.0, date(2008, 1, 2), date(2008, 12, 26)
        ),
        YearStats(
            "002130.SZ", 2009, 240, 0.03, 0.4, 0, 0, 9.1, date(2009, 1, 5), date(2009, 12, 30)
        ),
        YearStats(
            "002130.SZ", 2010, 240, 0.03, 0.4, 0, 0, 9.2, date(2010, 1, 4), date(2010, 12, 31)
        ),
    ]
    audit = summarize(stats)
    assert audit.rows_over_ceiling == 0
    assert audit.rows_within_year_outlier == 0
    targets = repair_targets(stats, audit.needs_refetch_symbols)
    assert targets == {"002130.SZ": (date(2007, 1, 4), date(2010, 12, 31))}


def test_summarize_classifies_whole_series_as_needing_external_anchor():
    """整只序列都歪时内部没有参照，只能显式报「需外部锚」，不能算通过。"""
    stats = [
        YearStats("000001.SZ", 2025, 240, 1.9, 8.0, 200, 0, 1.9),
        YearStats("000001.SZ", 2026, 200, 2.1, 7.0, 180, 0, 2.0),
    ]
    audit = summarize(stats)
    assert audit.symbols_needing_external_anchor == 1
    assert audit.percent_suspect_symbols == ["000001.SZ"]
    assert audit.anomalies > 0


def test_summarize_reports_ambiguous_instead_of_passing():
    """中位换手落在 2%~10% 时两种口径都可能：判不了也要计数，不能当正常。"""
    stats = [YearStats("600000.SH", 2026, 240, 0.05, 0.9, 0, 0, 30.0)]
    audit = summarize(stats)
    assert audit.symbols_needing_external_anchor == 0
    assert audit.symbols_ambiguous_anchor == 1
    # 只报计数等于没法逐个去主源定案，名单必须留得下来
    assert audit.ambiguous_symbols == ["600000.SH"]
    assert audit.anomalies == 0  # 可疑未证实：不进异常，也不声称干净


def test_repair_targets_unions_and_uses_stored_range():
    stats = [
        YearStats(
            "000033.SZ", 2007, 242, 6.3, 21.9, 237, 0, 0.016, date(2007, 1, 4), date(2007, 12, 28)
        ),
        YearStats(
            "000033.SZ", 2008, 200, 0.03, 0.4, 0, 0, 1.6, date(2008, 1, 2), date(2008, 12, 26)
        ),
        YearStats(
            "600000.SH", 2026, 200, 0.02, 0.3, 0, 0, 30.0, date(2026, 1, 5), date(2026, 10, 30)
        ),
        YearStats(
            "300750.SZ", 2026, 200, 3.1, 9.0, 0, 0, 0.5, date(2026, 1, 5), date(2026, 10, 30)
        ),
    ]
    targets = repair_targets(stats, extra_symbols=["300750.SZ"])
    # 600000.SH 内部完全自洽且换手正常 → 不必修；300750.SZ 靠外部锚分类进来
    assert set(targets) == {"000033.SZ", "300750.SZ"}
    assert targets["000033.SZ"] == (date(2007, 1, 4), date(2008, 12, 26))


# ---- 阶段 A：离线换算 ----


def test_repair_partition_divides_only_violations():
    frame = _bars([0.0096, 3.5, 5.0])
    fixed, details = repair_partition(frame)
    assert len(details) == 1
    assert fixed["turnover_rate"].tolist() == pytest.approx([0.0096, 0.035, 0.05])
    assert details[0]["before"].tolist() == [3.5, 5.0]
    assert details[0]["after"].tolist() == pytest.approx([0.035, 0.05])


def test_repair_partition_leaves_clean_frame_untouched():
    frame = _bars([0.0096, 0.01, 0.02])
    fixed, details = repair_partition(frame)
    assert details == []
    assert fixed is frame


def test_repair_fraction_ceiling_dry_run_does_not_write(tmp_path):
    store_daily(tmp_path, "000001.SZ", _bars([0.0096, 3.5, 0.02]))
    summary = repair_fraction_ceiling(tmp_path, apply=False)
    assert summary.rows == 1
    path = next(tmp_path.glob("daily/year=*/*.parquet"))
    assert pd.read_parquet(path)["turnover_rate"].max() == 3.5


def test_repair_fraction_ceiling_apply_clears_violations(tmp_path):
    store_daily(tmp_path, "000001.SZ", _bars([0.0096, 3.5, 0.02]))
    store_daily(tmp_path, "600519.SH", _bars([0.01, 0.02, 8.0]))
    summary = repair_fraction_ceiling(tmp_path, apply=True)
    assert (summary.files, summary.touched, summary.rows) == (2, 2, 2)
    for path in tmp_path.glob("daily/year=*/*.parquet"):
        assert pd.read_parquet(path)["turnover_rate"].max() <= 1.0


def test_repair_apply_writes_row_level_trail(tmp_path):
    """批量改写必须留逐行流水：事后能核对，也能按 before 还原。"""
    store_daily(tmp_path, "000001.SZ", _bars([0.0096, 3.5, 0.02]))
    trail = tmp_path / "trail.jsonl"
    summary = repair_fraction_ceiling(tmp_path, apply=True, log_path=trail)
    rows = [json.loads(line) for line in trail.read_text(encoding="utf-8").splitlines()]
    assert summary.rows == 1
    assert rows == [
        {
            "symbol": "000001.SZ",
            "year": 2026,
            "date": "2026-10-02",
            "before": 3.5,
            "after": pytest.approx(0.035),
        }
    ]


def test_repair_dry_run_writes_no_trail(tmp_path):
    store_daily(tmp_path, "000001.SZ", _bars([0.0096, 3.5, 0.02]))
    trail = tmp_path / "trail.jsonl"
    repair_fraction_ceiling(tmp_path, apply=False, log_path=trail)
    assert not trail.exists()


def test_repair_keeps_other_columns_untouched(tmp_path):
    """修口径不许顺带动价格。"""
    frame = _bars([0.0096, 3.5, 0.02])
    store_daily(tmp_path, "000001.SZ", frame)
    repair_fraction_ceiling(tmp_path, apply=True)
    after = pd.read_parquet(next(tmp_path.glob("daily/year=*/*.parquet")))
    assert after["close"].tolist() == frame["close"].tolist()
    assert after["amount"].tolist() == frame["amount"].tolist()


# ---- 阶段 B：全区间重抓 ----


def test_refetch_uses_full_stored_range_not_incremental(tmp_path):
    """增量同步只重写最近 7 天，历史歪块碰不到——重抓必须吃整段区间。"""
    calls: list[tuple[str, date, date]] = []

    class _Orch:
        def fetch_daily(self, symbol, start, end):
            calls.append((symbol, start, end))
            return _bars([0.0096, 0.01, 0.02]), "akshare"

        def close(self):
            pass

    summary = refetch_symbols(
        tmp_path,
        {"000001.SZ": (date(2007, 1, 4), date(2026, 10, 30))},
        workers=1,
        orchestrator=_Orch(),  # type: ignore[arg-type]
    )
    assert calls == [("000001.SZ", date(2007, 1, 4), date(2026, 10, 30))]
    assert summary.ok == 1


def test_refetch_reports_empty_and_error_without_silencing(tmp_path):
    class _Orch:
        def fetch_daily(self, symbol, start, end):
            if symbol == "600001.SH":
                return pd.DataFrame(), "akshare"
            raise RuntimeError("双源均失败")

        def close(self):
            pass

    ranges = {
        "600001.SH": (date(2026, 1, 1), date(2026, 3, 1)),
        "600002.SH": (date(2026, 1, 1), date(2026, 3, 1)),
    }
    summary = refetch_symbols(tmp_path, ranges, workers=1, orchestrator=_Orch())  # type: ignore[arg-type]
    assert (summary.ok, summary.empty, list(summary.failures)) == (0, 1, ["600002.SH"])


# ---- 主源对照：剩下的歪块是单位没修好，还是流通股本真变过 ----


def _stored(tmp_path: Path, turnover: list[float]) -> Path:
    store_daily(tmp_path, "600519.SH", _bars(turnover))
    return tmp_path


def _main_source(frame: pd.DataFrame):
    def fetch(symbol: str, start: date, end: date) -> pd.DataFrame:
        assert symbol == "600519.SH"
        return frame[(frame["date"] >= start) & (frame["date"] <= end)].copy()

    return fetch


def test_verify_agrees_with_main_source(tmp_path):
    values = [0.0096, 0.012, 0.021]
    dates = [date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)]
    main = pd.DataFrame({"date": dates, "turnover_rate": values})
    result = verify_stored_units(_stored(tmp_path, values), "600519.SH", fetch=_main_source(main))
    assert (result.verdict, result.rows_compared, result.rows_unit_break) == (
        "与主源同口径",
        3,
        0,
    )
    assert result.worst_ratio == pytest.approx(1.0)


def test_verify_catches_unrepaired_percent_on_one_side(tmp_path):
    """审计的 >1 判据抓不到真换手 <1% 的百分比行；逐日对照主源才抓得到。"""
    stored = [0.4614, 0.3399]
    main = pd.DataFrame(
        {
            "date": [date(2026, 10, 1), date(2026, 10, 2)],
            "turnover_rate": [0.004614, 0.003399],
        }
    )
    result = verify_stored_units(_stored(tmp_path, stored), "600519.SH", fetch=_main_source(main))
    assert result.verdict == "口径未修复"
    assert result.rows_unit_break == 2
    assert result.worst_ratio == pytest.approx(100.0)
    assert result.breaks[0]["store"] == 0.4614


def test_verify_reports_unverified_when_main_source_is_silent(tmp_path):
    """主源没有这个区间就只能判「未验证」——没有参照不等于口径干净。"""
    result = verify_stored_units(
        _stored(tmp_path, [0.0096, 0.012]), "600519.SH", fetch=lambda s, a, b: pd.DataFrame()
    )
    assert result.verdict == "未验证"
    assert (result.rows_compared, result.rows_only_in_store) == (0, 2)


def test_verify_counts_partial_overlap(tmp_path):
    main = pd.DataFrame({"date": [date(2026, 10, 1)], "turnover_rate": [0.0096]})
    result = verify_stored_units(
        _stored(tmp_path, [0.0096, 0.012]), "600519.SH", fetch=_main_source(main)
    )
    assert (result.verdict, result.rows_compared, result.rows_only_in_store) == (
        "与主源同口径",
        1,
        1,
    )


def test_verify_batch_survives_a_raising_symbol(tmp_path):
    def fetch(symbol: str, start: date, end: date) -> pd.DataFrame:
        raise ConnectionError("主源超时")

    _stored(tmp_path, [0.0096])
    results = verify_symbols_units(tmp_path, ["600519.SH"], fetch=fetch)
    assert results[0].verdict == "对照失败"
    assert "ConnectionError" in results[0].error


def test_verify_batch_reads_stored_range(tmp_path):
    """对照区间取自库里真实起止日，不是我传进去的子区间。"""
    seen: list[tuple[date, date]] = []

    def fetch(symbol: str, start: date, end: date) -> pd.DataFrame:
        seen.append((start, end))
        return pd.DataFrame({"date": [date(2026, 10, 1)], "turnover_rate": [0.0096]})

    _stored(tmp_path, [0.0096, 0.012])
    results = verify_symbols_units(tmp_path, ["600519.SH"], fetch=fetch)
    assert seen == [(date(2026, 10, 1), date(2026, 10, 2))]
    assert results[0].rows_compared == 1


# ---- 主链路门禁 ----


def _gate_backend(tmp_path: Path):
    from quant.pipeline.backend import DefaultBackend

    backend = DefaultBackend(MagicMock(), tmp_path, PipelineSettings())
    backend._trading_symbols = lambda end: []  # type: ignore[method-assign]
    backend._board_map = lambda symbols: {}  # type: ignore[method-assign]
    backend._status_frame = lambda start, end: pd.DataFrame()  # type: ignore[method-assign]
    backend._industry_panel = (  # type: ignore[method-assign]
        lambda symbols, start, end: pd.DataFrame()
    )
    backend._financial_meta = lambda trade_date: pd.DataFrame()  # type: ignore[method-assign]
    return backend


def test_find_ceiling_violations_returns_bad_rows():
    bad = find_ceiling_violations(_bars([0.0096, 2.5, 0.02]))
    assert len(bad) == 1
    assert bad["date"].tolist() == [date(2026, 10, 2)]


def test_find_ceiling_violations_requires_column():
    with pytest.raises(ValueError, match="turnover_rate"):
        find_ceiling_violations(pd.DataFrame({"date": [date(2026, 10, 1)]}))


def test_build_meta_gate_raises_on_percent_turnover(tmp_path):
    backend = _gate_backend(tmp_path)
    with pytest.raises(ValueError, match="小数口径"):
        backend._build_meta(
            ["600519.SH"], date(2026, 10, 1), date(2026, 10, 3), long=_bars([0.01, 0.02, 6.5])
        )


def test_build_meta_passes_when_units_are_clean(tmp_path):
    meta = _gate_backend(tmp_path)._build_meta(
        ["600519.SH"], date(2026, 10, 1), date(2026, 10, 3), long=_bars([0.01, 0.02, 0.03])
    )
    assert len(meta) == 3


def test_both_adapters_expose_the_same_fraction_contract():
    """两源必须给同一口径：一个换算、一个守卫，缺任何一个就会重新混单位。"""
    assert hasattr(AkShareAdapter(), "fetch_daily")
    assert hasattr(BaostockAdapter(), "fetch_daily")
    percent = pd.DataFrame(
        {
            "date": ["2026-10-01"],
            "code": ["sh.600519"],
            "open": ["10.0"],
            "high": ["11.0"],
            "low": ["9.0"],
            "close": ["10.5"],
            "volume": ["100000"],
            "amount": ["1e6"],
            "turn": ["0.96"],
            "pctChg": ["1"],
            "tradestatus": ["1"],
            "isST": ["0"],
        }
    )
    assert float(bs_normalize(percent, "600519.SH")["turnover_rate"].iloc[0]) == pytest.approx(
        0.0096
    )
    fraction = pd.DataFrame(
        {
            "date": ["2026-10-01"],
            "open": [10.0],
            "high": [11.0],
            "low": [9.0],
            "close": [10.5],
            "volume": [100000],
            "amount": [1e6],
            "turnover": [0.0096],
        }
    )
    assert float(ak_normalize(fraction, "600519.SH")["turnover_rate"].iloc[0]) == pytest.approx(
        0.0096
    )
