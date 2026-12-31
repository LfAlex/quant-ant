"""票 52 测试：硬过滤对「整列无值」失败关闭 + 资产负债表真实入库。

覆盖三件事：
- 整列无值 ⇒ 跳过并上报，不再把全部候选判为不合格（上报一路走到 API）；
- 单标的缺值 ⇒ 仍按原语义排除（这是覆盖问题，不是判定能力问题）；
- 资产总计 / 负债合计入库：口径、来源标注、空返回非零退出。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

import quant.api.repository as repository_module
import quant.pipeline.backend as backend_module
from quant.api.repository import PgRepository
from quant.api.schemas import SignalsResponse
from quant.data.financial import BalanceSheet, store_balance_sheet
from quant.data.ingestion.akshare_adapter import parse_akshare_balance_sheet
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineContext, PipelineSettings
from quant.pipeline.freshness import check_signals
from quant.strategy.config import FilterConfig, load_strategy_config
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.filters import apply_filters
from quant.strategy.store import BoardWrite, StoredStrategy

TRADE_DATE = date(2026, 10, 30)
PREV_DATE = date(2026, 10, 29)
SYMBOLS = ["S1", "S2", "S3", "S4"]


def make_meta(debt: dict[str, float | None], roe: dict[str, float | None]) -> pd.DataFrame:
    """两日面板 meta（引擎用）：只放本票关心的两列，其余列全部有值。"""
    rows = [
        {
            "trade_date": stamp,
            "symbol": symbol,
            "board": "主板",
            "industry": "电子",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": 100.0,
            "roe": roe[symbol],
            "debt_ratio": debt[symbol],
        }
        for stamp in (PREV_DATE, TRADE_DATE)
        for symbol in SYMBOLS
    ]
    return pd.DataFrame(rows).set_index(["trade_date", "symbol"])


def make_day_meta(debt: dict[str, float | None], roe: dict[str, float | None]) -> pd.DataFrame:
    """apply_filters 的入参契约：单日截面、index=symbol。"""
    return make_meta(debt, roe).xs(TRADE_DATE, level="trade_date")


ALL_ROE = {symbol: 0.2 for symbol in SYMBOLS}


# ---- 验收 3/4：meta 列整列无值 vs 单标的缺值 ----


def test_all_nan_meta_column_is_skipped_and_reported() -> None:
    """debt_ratio 整列无值 ⇒ 不淘汰任何候选，但必须上报为不可判定。"""
    meta = make_day_meta({symbol: None for symbol in SYMBOLS}, ALL_ROE)
    result = apply_filters(meta, FilterConfig(debt_ratio_max=0.7))
    assert result.eligible == SYMBOLS
    assert result.excluded == {}
    assert result.unavailable == ["debt_ratio"]


def test_partial_nan_still_excludes_that_symbol() -> None:
    """列里有值 ⇒ 单个标的缺值仍按排除处理，且不算「不可判定」。"""
    meta = make_day_meta({"S1": 0.3, "S2": 0.9, "S3": None, "S4": 0.4}, ALL_ROE)
    result = apply_filters(meta, FilterConfig(debt_ratio_max=0.7))
    assert result.eligible == ["S1", "S4"]
    assert result.excluded == {"S2": "debt_ratio", "S3": "debt_ratio"}
    assert result.unavailable == []


def test_fully_populated_column_matches_pre_ticket_behaviour() -> None:
    """回归：列有值时行为与本票之前完全一致（不受失败关闭改动影响）。"""
    meta = make_day_meta({"S1": 0.3, "S2": 0.9, "S3": 0.95, "S4": 0.4}, ALL_ROE)
    result = apply_filters(meta, FilterConfig(roe_min=0.15, debt_ratio_max=0.7))
    assert result.eligible == ["S1", "S4"]
    assert result.excluded == {"S2": "debt_ratio", "S3": "debt_ratio"}
    assert result.unavailable == []


def test_roe_column_all_nan_excludes_nothing_but_reports() -> None:
    meta = make_day_meta({"S1": 0.3, "S2": 0.9, "S3": 0.4, "S4": 0.4}, {s: None for s in SYMBOLS})
    result = apply_filters(meta, FilterConfig(roe_min=0.15, debt_ratio_max=0.7))
    assert result.unavailable == ["roe"]
    assert result.eligible == ["S1", "S3", "S4"]


def test_limit_filter_is_judgable_when_only_one_column_has_values() -> None:
    """涨跌停要两列都整列无值才算不可判定——一列有值就足以判定。"""
    rows = [
        {
            "symbol": symbol,
            "is_st": False,
            "tradestatus": 1,
            "limit_up": True if symbol == "S1" else np.nan,
            "limit_down": np.nan,
        }
        for symbol in SYMBOLS
    ]
    meta = pd.DataFrame(rows).set_index("symbol")
    result = apply_filters(meta, FilterConfig(limit=False))
    assert result.unavailable == []
    assert result.excluded == {"S1": "limit"}


def test_missing_meta_column_still_raises() -> None:
    """列根本不存在 ≠ 列存在但整列无值：配置了过滤器就要求列存在。"""
    meta = pd.DataFrame([{"symbol": "S1", "is_st": False}]).set_index("symbol")
    with pytest.raises(ValueError, match="debt_ratio"):
        apply_filters(meta, FilterConfig(debt_ratio_max=0.7))


# ---- 验收 3/4：因子阈值硬约束同样区分整列无值 ----


def panel(values: dict[str, float | None], dates: list[date]) -> pd.DataFrame:
    return pd.DataFrame(
        [{**values} for _ in dates],
        index=pd.Index(dates),
        columns=pd.Index(SYMBOLS),
        dtype=float,
    )


def make_strategy(
    *,
    factor_min: dict[str, float] | None = None,
    factor_max: dict[str, float] | None = None,
    pe_values: dict[str, float | None],
) -> ConfigurableStrategy:
    config = load_strategy_config(
        {
            "name": "硬过滤体检",
            "factors": [{"name": "pe_ttm", "weight": 1.0}],
            "filters": {
                "st": True,
                "suspend": True,
                "limit": True,
                "factor_min": factor_min or {},
                "factor_max": factor_max or {},
            },
            "selection": {"top_n": 4, "max_weight": 1.0, "weighting": "fixed"},
        }
    )
    return ConfigurableStrategy(
        config,
        factor_panels={"pe_ttm": panel(pe_values, [PREV_DATE, TRADE_DATE])},
        meta=make_meta({s: 0.3 for s in SYMBOLS}, ALL_ROE),
    )


def test_factor_constraint_with_empty_day_is_skipped_and_reported() -> None:
    """当日因子整列无值 ⇒ 该硬约束不可判定：跳过并上报，不清零候选池。"""
    strategy = make_strategy(
        factor_max={"pe_ttm": 20.0},
        pe_values={symbol: None for symbol in SYMBOLS},
    )
    result = strategy.filter_universe(TRADE_DATE)
    assert result.eligible == SYMBOLS
    assert result.unavailable == ["factor:pe_ttm"]


def test_factor_constraint_missing_symbol_still_excludes() -> None:
    strategy = make_strategy(
        factor_max={"pe_ttm": 20.0},
        pe_values={"S1": 10.0, "S2": 30.0, "S3": None, "S4": 15.0},
    )
    result = strategy.filter_universe(TRADE_DATE)
    assert result.eligible == ["S1", "S4"]
    assert result.excluded == {"S2": "factor:pe_ttm", "S3": "factor:pe_ttm"}
    assert result.unavailable == []


def test_factor_constraint_regression_when_all_populated() -> None:
    strategy = make_strategy(
        factor_min={"pe_ttm": 5.0},
        factor_max={"pe_ttm": 20.0},
        pe_values={"S1": 10.0, "S2": 30.0, "S3": 1.0, "S4": 15.0},
    )
    result = strategy.filter_universe(TRADE_DATE)
    assert result.eligible == ["S1", "S4"]
    assert result.excluded == {"S2": "factor:pe_ttm", "S3": "factor:pe_ttm"}
    assert result.unavailable == []


def test_generate_signals_exposes_last_filter() -> None:
    strategy = make_strategy(
        factor_max={"pe_ttm": 20.0},
        pe_values={symbol: None for symbol in SYMBOLS},
    )
    assert strategy.last_filter is None
    strategy.generate_signals(TRADE_DATE)
    assert strategy.last_filter is not None
    assert strategy.last_filter.unavailable == ["factor:pe_ttm"]


# ---- 验收 3：主链路明细可见 ----


class _NoopConn:
    def cursor(self) -> Any:
        raise AssertionError("本用例不该触库")

    def commit(self) -> None:
        return None

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_: Any) -> None:
        return None


def _backend(tmp_path: Path) -> DefaultBackend:
    return DefaultBackend(_NoopConn(), tmp_path, PipelineSettings())  # type: ignore[arg-type]


def _stored(config_name: str = "硬过滤体检") -> StoredStrategy:
    config = load_strategy_config(
        {
            "name": config_name,
            "factors": [{"name": "pe_ttm", "weight": 1.0}],
            "filters": {"st": True, "suspend": True, "limit": True, "factor_max": {"pe_ttm": 20.0}},
            "selection": {"top_n": 4, "max_weight": 1.0, "weighting": "fixed"},
        }
    )
    return StoredStrategy(
        strategy_id=7,
        name=config_name,
        version=1,
        config=config,
        lineage={},
        status="active",
    )


def _stub_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backend_module, "augment_reason_codes", lambda conn, td, sigs: list(sigs))
    monkeypatch.setattr(
        backend_module,
        "save_signals",
        lambda conn, sid, td, sigs: BoardWrite(
            strategy_id=sid, trade_date=td, inserted=len(sigs), deleted=0
        ),
    )
    monkeypatch.setattr(backend_module, "market_summary", lambda conn, td: {})


def _patch_backend(
    monkeypatch: pytest.MonkeyPatch,
    backend: DefaultBackend,
    item: StoredStrategy,
    *,
    pe_values: dict[str, float | None] | None = None,
) -> None:
    monkeypatch.setattr(backend, "_active_configs", lambda trade_date: [item])
    monkeypatch.setattr(
        backend,
        "_build_meta",
        lambda symbols, start, end, **kwargs: make_meta({s: 0.3 for s in SYMBOLS}, ALL_ROE),
    )
    values = pe_values if pe_values is not None else {symbol: None for symbol in SYMBOLS}
    monkeypatch.setattr(
        backend,
        "_load_panels",
        lambda config, start, end, **kwargs: {"pe_ttm": panel(values, [PREV_DATE, TRADE_DATE])},
    )


def test_backend_signals_reports_filter_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _backend(tmp_path)
    item = _stored()
    _patch_backend(monkeypatch, backend, item)

    ctx = PipelineContext(
        trade_date=TRADE_DATE, data_snapshot_date=TRADE_DATE, symbols=list(SYMBOLS)
    )
    detail = backend.signals(ctx)
    assert detail["filter_unavailable"] == {"硬过滤体检": ["factor:pe_ttm"]}
    assert ctx.filter_unavailable[7] == ["factor:pe_ttm"]


def test_backend_publish_marks_list_unreliable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _backend(tmp_path)
    item = _stored()
    _patch_backend(monkeypatch, backend, item)
    _stub_publish(monkeypatch)

    ctx = PipelineContext(
        trade_date=TRADE_DATE, data_snapshot_date=TRADE_DATE, symbols=list(SYMBOLS)
    )
    backend.signals(ctx)
    detail = backend.publish(ctx)
    assert detail["unreliable"] == {"硬过滤体检": ["factor:pe_ttm"]}
    assert "本应被排除" in detail["unreliable_reason"]


def test_backend_publish_clean_when_filters_judgable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _backend(tmp_path)
    item = _stored()
    _patch_backend(
        monkeypatch, backend, item, pe_values={"S1": 10.0, "S2": 12.0, "S3": 14.0, "S4": 16.0}
    )
    _stub_publish(monkeypatch)

    ctx = PipelineContext(
        trade_date=TRADE_DATE, data_snapshot_date=TRADE_DATE, symbols=list(SYMBOLS)
    )
    detail = backend.signals(ctx)
    assert "filter_unavailable" not in detail
    assert "unreliable" not in backend.publish(ctx)


# ---- 验收 5：新鲜度告警 ----


class _StepsConn:
    """按 SQL 关键字回放：pipeline_run 步骤、strategy_signal 计数、策略名。"""

    def __init__(
        self, steps: list[dict], counts: list[tuple[int, int]], names: list[tuple[int, str]]
    ):
        self.steps = steps
        self.counts = counts
        self.names = names
        self._rows: list[Any] = []

    def cursor(self) -> Any:
        return self

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        if "FROM pipeline_run" in text:
            self._rows = [(self.steps,)]
        elif "FROM strategy_signal" in text:
            self._rows = list(self.counts)
        elif "FROM strategy_config" in text:
            self._rows = list(self.names)
        else:  # pragma: no cover - 防呆
            raise AssertionError(f"未预期的 SQL：{text}")

    def fetchall(self) -> list[Any]:
        if self._rows and len(self._rows[0]) == 1:
            return list(self._rows[0][0])
        return list(self._rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


def test_freshness_alerts_on_unavailable_filters() -> None:
    steps = [
        {
            "name": "publish",
            "detail": {
                "published": {"价值低估值v1": 3},
                "unreliable": {"价值低估值v1": ["debt_ratio"]},
            },
        },
    ]
    conn = _StepsConn(steps, [(9, 3)], [])
    check = check_signals(conn, TRADE_DATE, [9])
    assert check.ok is False
    assert "debt_ratio" in check.detail
    assert "价值低估值v1" in check.detail


def test_freshness_passes_when_nothing_unavailable() -> None:
    steps = [{"name": "publish", "detail": {"published": {"价值低估值v1": 3}}}]
    conn = _StepsConn(steps, [(9, 3)], [])
    check = check_signals(conn, TRADE_DATE, [9])
    assert check.ok is True
    assert "不可判定" not in check.detail


# ---- 验收 3（续）：同一份 steps 明细经 API 可见 ----


class _ApiConn:
    """API 用例：只回放 pipeline_run 的 steps，其余 SQL 触达即失败。"""

    def __init__(self, steps: list[dict]):
        self.steps = steps
        self._rows: list[Any] = []

    def cursor(self) -> Any:
        return self

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        if "FROM stock" in text:
            self._rows = []
            return
        if "FROM pipeline_run" not in text:  # pragma: no cover - 防呆
            raise AssertionError(f"未预期的 SQL：{text}")
        self._rows = [(self.steps,)]

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:  # pragma: no cover - 未用到
        return list(self._rows)

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


def _repo(tmp_path: Path, steps: list[dict], monkeypatch: pytest.MonkeyPatch) -> PgRepository:
    monkeypatch.setattr(repository_module, "get_strategy", lambda conn, sid: _stored())
    monkeypatch.setattr(
        repository_module,
        "get_signals",
        lambda conn, sid, td: [
            SimpleNamespace(
                rank=1,
                symbol="S1",
                score=0.5,
                weight=1.0,
                reason_codes=["pe_ttm:1"],
                factor_contributions={"pe_ttm": 0.5},
            )
        ],
    )
    monkeypatch.setattr(repository_module, "get_signal_hits", lambda conn, sid, td: {})
    monkeypatch.setattr(repository_module, "market_summary", lambda conn, td: {"up": 10})
    return PgRepository(tmp_path, connect_fn=lambda: _ApiConn(steps))  # type: ignore[arg-type]


def test_api_signals_surface_filter_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """整列无值跳过的硬过滤，从 pipeline_run.steps 一路走到榜单响应字段。"""
    repo = _repo(
        tmp_path,
        [
            {
                "name": "publish",
                "detail": {
                    "published": {"硬过滤体检": 1},
                    "unreliable": {"硬过滤体检": ["debt_ratio"]},
                },
            },
        ],
        monkeypatch,
    )
    payload = repo.signals(7, TRADE_DATE)
    assert payload["filter_unavailable"] == ["debt_ratio"]
    assert SignalsResponse(**payload).filter_unavailable == ["debt_ratio"]


def test_api_signals_filter_unavailable_empty_when_judgable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(
        tmp_path,
        [{"name": "publish", "detail": {"published": {"硬过滤体检": 1}}}],
        monkeypatch,
    )
    assert repo.signals(7, TRADE_DATE)["filter_unavailable"] == []


# ---- 验收 1：资产负债表解析与入库 ----


def balance_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "股票代码": ["600519", "000001", "300750", "900900", "430047"],
            "股票简称": ["贵州茅台", "平安银行", "宁德时代", "B股", "国航远洋"],
            "资产-总资产": ["2.4676e+11", "5.4e+12", "2.4e+11", "1.0e+09", "6.0e+09"],
            "负债-总负债": ["4.8e+10", "4.95e+12", "1.3e+11", "5.0e+08", "3.0e+09"],
            "资产负债率": ["19.45", "91.67", "54.17", "50.0", "50.0"],
            "公告日期": ["2026-04-30", "2026-04-25", "", "--", "2026-04-29"],
        }
    )


def test_parse_akshare_balance_sheet_uses_total_columns() -> None:
    rows = parse_akshare_balance_sheet(balance_frame(), "2026Q1")
    by_symbol = {row.symbol: row for row in rows}
    assert set(by_symbol) == {"600519.SH", "000001.SZ", "300750.SZ", "430047.BJ"}
    moutai = by_symbol["600519.SH"]
    assert moutai.total_assets == pytest.approx(246_760_000_000.0)
    assert moutai.total_liab == pytest.approx(48_000_000_000.0)
    assert moutai.report_period == "2026Q1"
    assert moutai.announce_date == date(2026, 4, 30)
    # 源没给公告日 ⇒ None（由入库层决定回退口径），不猜测
    assert by_symbol["300750.SZ"].announce_date is None


def test_parse_akshare_balance_sheet_rejects_changed_columns() -> None:
    frame = balance_frame().rename(columns={"资产-总资产": "资产-总资产合计"})
    with pytest.raises(ValueError, match="接口变更"):
        parse_akshare_balance_sheet(frame, "2026Q1")


def test_parse_akshare_balance_sheet_drops_invalid_rows() -> None:
    frame = pd.DataFrame(
        {
            "股票代码": ["600519", "600520", "600521"],
            "资产-总资产": [np.nan, "0", "-1"],
            "负债-总负债": ["1e8", "1e8", "1e8"],
            "公告日期": ["2026-04-30", "2026-04-30", "2026-04-30"],
        }
    )
    assert parse_akshare_balance_sheet(frame, "2026Q1") == []


def test_parse_akshare_balance_sheet_empty_frame_returns_nothing() -> None:
    assert parse_akshare_balance_sheet(pd.DataFrame(), "2026Q1") == []


class _BalanceCursor:
    def __init__(self, conn: _BalanceConn) -> None:
        self.conn = conn

    def __enter__(self) -> _BalanceCursor:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        if text.startswith("SELECT symbol, report_period FROM financial_report"):
            self._rows = [
                (symbol, period) for symbol, period in self.conn.existing if period == params[0]
            ]
        elif text.startswith("SELECT symbol FROM stock"):
            self._rows = [(symbol,) for symbol in self.conn.universe]
        elif text.startswith("SELECT min(cal_date)"):
            self._rows = [(date(2026, 5, 4),)]
        else:  # pragma: no cover - 防呆
            raise AssertionError(f"未预期的 SQL：{text}")

    @property
    def _fetchone_rows(self) -> list[Any]:
        return self._rows

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def executemany(self, sql: str, seq: Any) -> None:
        text = " ".join(sql.split())
        rows = list(seq)
        if text.startswith("UPDATE"):
            self.conn.updates.extend(rows)
        elif text.startswith("INSERT"):
            self.conn.inserts.extend(rows)

    # psycopg 的 cursor 也暴露 rowcount，本测试用不到具体值
    rowcount = 0


class _BalanceConn:
    def __init__(self, existing: list[tuple[str, str]], universe: list[str]) -> None:
        self.existing = existing
        self.universe = universe
        self.updates: list[Any] = []
        self.inserts: list[Any] = []

    def cursor(self) -> _BalanceCursor:
        return _BalanceCursor(self)


def test_store_balance_sheet_updates_existing_without_touching_source() -> None:
    conn = _BalanceConn([("600519.SH", "2026Q1")], ["600519.SH"])
    counts = store_balance_sheet(
        conn,
        [
            BalanceSheet(
                symbol="600519.SH", report_period="2026Q1", total_assets=2.4e11, total_liab=4.8e10
            )
        ],
    )
    assert counts == {"updated": 1, "inserted": 0, "skipped": 0}
    assert conn.updates == [(2.4e11, 4.8e10, "akshare_zcfz_em", "600519.SH", "2026Q1")]
    assert conn.inserts == []


def test_store_balance_sheet_inserts_missing_row_with_real_announce_date() -> None:
    conn = _BalanceConn([], ["600519.SH"])
    counts = store_balance_sheet(
        conn,
        [
            BalanceSheet(
                symbol="600519.SH",
                report_period="2026Q1",
                total_assets=2.4e11,
                total_liab=4.8e10,
                announce_date=date(2026, 4, 30),
            )
        ],
    )
    assert counts == {"updated": 0, "inserted": 1, "skipped": 0}
    symbol, period, announce, avail, assets, liab, source, balance_source = conn.inserts[0]
    assert (symbol, period, announce, avail) == (
        "600519.SH",
        "2026Q1",
        date(2026, 4, 30),
        date(2026, 5, 4),
    )
    assert (assets, liab) == (2.4e11, 4.8e10)
    assert source == balance_source == "akshare_zcfz_em"


def test_store_balance_sheet_falls_back_to_statutory_date() -> None:
    conn = _BalanceConn([], ["600519.SH"])
    store_balance_sheet(
        conn,
        [
            BalanceSheet(
                symbol="600519.SH", report_period="2026Q3", total_assets=1e9, total_liab=1e8
            )
        ],
    )
    assert conn.inserts[0][2] == date(2026, 10, 31)


def test_store_balance_sheet_skips_symbols_outside_universe() -> None:
    """symbol 外键：标的不在 stock 表 ⇒ 不入库也不补 0，计入 skipped 供日志核对。"""
    conn = _BalanceConn([], ["600519.SH"])
    counts = store_balance_sheet(
        conn,
        [
            BalanceSheet(
                symbol="600519.SH", report_period="2026Q1", total_assets=1e9, total_liab=1e8
            ),
            BalanceSheet(
                symbol="900900.SH", report_period="2026Q1", total_assets=1e9, total_liab=1e8
            ),
        ],
    )
    assert counts == {"updated": 0, "inserted": 1, "skipped": 1}


def test_store_balance_sheet_empty_input_is_noop() -> None:
    conn = _BalanceConn([], [])
    assert store_balance_sheet(conn, []) == {"updated": 0, "inserted": 0, "skipped": 0}


# ---- 验收 1：空返回必须非零退出 ----


class _StubAk:
    def __init__(self, frame: pd.DataFrame) -> None:
        self.frame = frame

    def fetch_balance_sheet(self, report_date: str) -> pd.DataFrame:
        return self.frame


class _ScriptConn:
    """脚本级假连接：只回放 coverage 查询并记录是否 commit。"""

    def __init__(self, log: list[str]) -> None:
        self.log = log

    def __enter__(self) -> _ScriptConn:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def cursor(self) -> _ScriptConn:
        return self

    def execute(self, sql: str, params: Any = None) -> None:
        self.log.append(" ".join(sql.split())[:40])

    def fetchone(self) -> tuple[int, int, int]:
        return (0, 0, 0)

    def commit(self) -> None:
        self.log.append("commit")


def test_ingest_period_raises_on_empty_source() -> None:
    from scripts.ingest_balance_sheet import ingest_period

    with pytest.raises(RuntimeError, match="空表"):
        ingest_period(_StubAk(pd.DataFrame()), None, "20260331")  # type: ignore[arg-type]


def test_ingest_period_raises_when_no_valid_rows() -> None:
    from scripts.ingest_balance_sheet import ingest_period

    frame = pd.DataFrame(
        {
            "股票代码": ["600519", "600520"],
            "资产-总资产": ["0", np.nan],
            "负债-总负债": ["1e8", "1e8"],
            "公告日期": ["2026-04-30", "2026-04-30"],
        }
    )
    with pytest.raises(RuntimeError, match="无一有效"):
        ingest_period(_StubAk(frame), None, "20260331")  # type: ignore[arg-type]


def test_ingest_period_dry_run_counts_without_touching_db() -> None:
    from scripts.ingest_balance_sheet import ingest_period

    counts = ingest_period(_StubAk(balance_frame()), None, "20260331", dry_run=True)  # type: ignore[arg-type]
    assert counts == {"fetched": 5, "valid": 4, "dropped": 1}


def test_main_exits_nonzero_when_source_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """源返回空表 ⇒ 非零退出，且不写进度文件（下次仍需重跑这一期）。"""
    import scripts.ingest_balance_sheet as script

    progress = tmp_path / "progress.json"
    monkeypatch.setattr(script, "PROGRESS_FILE", progress)
    monkeypatch.setattr(script, "AkShareAdapter", lambda *a, **k: _StubAk(pd.DataFrame()))
    monkeypatch.setattr(script, "get_conn", lambda: _ScriptConn([]))
    monkeypatch.setattr(script, "setup_logger", lambda *a, **k: None)
    monkeypatch.setattr(script.sys, "argv", ["x", "--periods", "20260331"])
    assert script.main() == 1
    assert not progress.exists()


def test_main_exits_zero_and_records_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import scripts.ingest_balance_sheet as script

    progress = tmp_path / "progress.json"
    monkeypatch.setattr(script, "PROGRESS_FILE", progress)
    monkeypatch.setattr(script, "AkShareAdapter", lambda *a, **k: _StubAk(balance_frame()))
    monkeypatch.setattr(script, "get_conn", lambda: _ScriptConn([]))
    monkeypatch.setattr(
        script,
        "store_balance_sheet",
        lambda conn, rows: {"updated": len(rows), "inserted": 0, "skipped": 0},
    )
    monkeypatch.setattr(script, "setup_logger", lambda *a, **k: None)
    monkeypatch.setattr(script.sys, "argv", ["x", "--periods", "20260331"])
    assert script.main() == 0
    assert json.loads(progress.read_text(encoding="utf-8")) == ["20260331"]


def test_report_dates_skips_future_periods() -> None:
    from scripts.ingest_balance_sheet import report_dates

    assert report_dates(2026, 2026, today=date(2026, 5, 1)) == ["20260331"]
    assert report_dates(2025, 2026, today=date(2026, 1, 1))[-1] == "20251231"
