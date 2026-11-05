"""票 58 回归：双源事件台账、生效值与写入顺序无关、分歧可复现、事件新鲜度门禁、脏版本标记。

打真实 PG（独立 schema，表结构 `LIKE public.* INCLUDING ALL`）与真实函数——不用「断言 SQL 文本」
代替行为。PG 或目标表不可用时整文件 skip，不伪装成通过。
"""

from __future__ import annotations

import contextlib
import subprocess
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd
import psycopg
import pytest

import scripts.adjudicate_event as adjudicate_cli
import scripts.ingest_events as ingest_cli
from quant.core.config import get_settings
from quant.core.version import code_version, source_fingerprint, version_detail
from quant.data.adjust import CorporateEvent
from quant.data.events import (
    AMOUNT_TOLERANCE,
    RULING_NO_EVENTS,
    SOURCE_PRIORITY,
    VENDOR_SOURCES,
    EventRuling,
    list_conflicts,
    load_source_observations,
    merge_event_lists,
    no_event_symbols,
    store_events,
    store_ruling,
)
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.qfq_validation import (
    ADD_BACK_TOL,
    CAUSE_EVENT_MISSING,
    CAUSE_NOISE,
    CAUSE_PLAN_OMITTED,
    STATUS_MISMATCH,
    compare_qfq_series,
    diagnose_residual,
    ledger_cash_by_date,
)
from quant.lineage import (
    FactorLineage,
    StrategyLineage,
    get_factor_lineage,
    get_strategy_lineage,
    record_factor_lineage,
    record_strategy_lineage,
)
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineContext
from quant.pipeline.freshness import (
    check_dividend_gap_scan,
    check_event_conflicts,
    check_event_source_lag,
    check_event_symbol_coverage,
    check_events,
    run_event_gate,
)

SCHEMA = "ticket58_test"
TABLES = (
    "corporate_event",
    "corporate_event_source",
    "corporate_event_ruling",
    "corporate_event_attempt",
    "trade_calendar",
    "factor_lineage",
    "strategy_config",
)
EX_DATE = date(2026, 6, 19)
TRADE_DATE = date(2026, 10, 30)


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - 没有 PG 就不算通过，也不算失败
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑 scripts/bootstrap_db.sql")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture(autouse=True)
def clean(request: pytest.FixtureRequest) -> Iterator[None]:
    if "pg" not in request.fixturenames:
        yield  # 纯逻辑测试（合并、版本指纹）不连库，PG 缺失时也不该被跳过
        return
    conn: psycopg.Connection = request.getfixturevalue("pg")
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    yield


def _event(
    symbol: str,
    ex_date: date = EX_DATE,
    source: str = "akshare",
    *,
    cash: str = "0.50",
    shares: str = "0",
    event_type: str = "cash_div",
) -> CorporateEvent:
    return CorporateEvent(
        symbol=symbol,
        ex_date=ex_date,
        event_type=event_type,
        cash_per_share=Decimal(cash),
        share_ratio=Decimal(shares),
        alloc_price=None,
        alloc_ratio=None,
        announce_date=ex_date - timedelta(days=40),
        source=source,
    )


def _frame(symbol: str, source: str, rows: list[tuple[date, str, str]]) -> pd.DataFrame:
    """适配器输出的标准事件 frame（`events_from_frame` 的输入形状）。"""
    return pd.DataFrame(
        {
            "symbol": [symbol] * len(rows),
            "ex_date": [row[0] for row in rows],
            "event_type": [row[1] for row in rows],
            "cash_per_share": [row[2] for row in rows],
            "share_ratio": ["0"] * len(rows),
            "announce_date": [None] * len(rows),
            "source": [source] * len(rows),
        }
    )


def _effective(pg: psycopg.Connection, symbol: str) -> tuple[float, str]:
    with pg.cursor() as cur:
        cur.execute(
            "SELECT cash_per_share, source FROM corporate_event "
            "WHERE symbol = %s AND ex_date = %s AND event_type = 'cash_div'",
            (symbol, EX_DATE),
        )
        row = cur.fetchone()
    assert row is not None, f"{symbol} 没有生效事件行"
    return float(row[0]), str(row[1])


def _seed_calendar(pg: psycopg.Connection, days: list[date]) -> None:
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true) "
            "ON CONFLICT (cal_date) DO UPDATE SET is_open = true",
            [(day,) for day in days],
        )


def _trading_days(end: date, count: int) -> list[date]:
    """倒推 count 个工作日（测试自带日历，不依赖真日历长度）。"""
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(days)


# ---- 验收 1/2：并集、生效值与写入顺序无关、分歧可复现 ----


def test_effective_value_does_not_depend_on_write_order(pg: psycopg.Connection) -> None:
    """同 key 两源金额不同：先写 akshare 与先写 baostock，生效值必须是同一个（源优先级定）。"""
    store_events(
        pg,
        [
            _event("600001.SH", source="akshare"),
            _event("600001.SH", source="baostock", cash="0.40"),
        ],
    )
    store_events(
        pg,
        [
            _event("600002.SH", source="baostock", cash="0.40"),
            _event("600002.SH", source="akshare"),
        ],
    )

    assert _effective(pg, "600001.SH") == (0.50, "akshare")
    assert _effective(pg, "600002.SH") == (0.50, "akshare")


def test_later_backup_source_write_does_not_overwrite_effective(pg: psycopg.Connection) -> None:
    """台账里已有主源观测时，只送备源数据不得改掉生效值——只能改掉分歧清单。"""
    store_events(pg, [_event("600003.SH", source="akshare", cash="0.50")])
    result = store_events(pg, [_event("600003.SH", source="baostock", cash="0.40")])

    assert _effective(pg, "600003.SH") == (0.50, "akshare")
    assert result.written == 1
    conflicts = list_conflicts(pg, symbols=["600003.SH"])
    assert [(item.field, item.observed) for item in conflicts] == [
        ("cash_per_share", {"akshare": 0.5, "baostock": 0.4})
    ]
    assert conflicts[0].effective_source == "akshare"


def test_conflict_list_is_reproducible_from_ledger(pg: psycopg.Connection) -> None:
    """分歧不落额外表：任何时候从台账重算都必须得到同一份清单。"""
    store_events(
        pg,
        [
            _event("600004.SH", source="akshare", cash="0.50"),
            _event("600004.SH", source="baostock", cash="0.44"),
        ],
    )

    first = [item.to_dict() for item in list_conflicts(pg)]
    second = [item.to_dict() for item in list_conflicts(pg)]

    assert len(first) == 1
    assert first == second


def test_merge_is_a_union_not_a_primary_source_short_circuit() -> None:
    """并集：单源独有的 key 照收；两源都有的 key 只算一次。"""
    merged = merge_event_lists(
        {
            "akshare": [_event("600005.SH", EX_DATE, cash="0.50")],
            "baostock": [
                _event("600005.SH", EX_DATE, source="baostock", cash="0.40"),
                _event("600005.SH", date(2025, 6, 20), source="baostock", cash="0.20"),
            ],
        }
    )

    assert merged.union_keys == 2
    assert merged.both_source_keys == 1
    assert merged.single_source_keys == 1
    assert [item.ex_date for item in merged.events] == [date(2025, 6, 20), EX_DATE]
    assert len(merged.conflicts) == 1


def test_rounding_noise_inside_tolerance_is_not_a_conflict(pg: psycopg.Connection) -> None:
    """每股口径按「每 10 股」各自取整的差 ≤ 1e-4，不算分歧。"""
    assert AMOUNT_TOLERANCE == 1e-4
    result = store_events(
        pg,
        [
            _event("600006.SH", source="akshare", cash="0.123456"),
            _event("600006.SH", source="baostock", cash="0.123500"),
        ],
    )

    assert result.conflicts == []
    assert result.ok is True


def test_ledger_keeps_every_source_observation(pg: psycopg.Connection) -> None:
    """两源观测都留在台账里，才谈得上「按源看新鲜度」和事后裁决。"""
    store_events(
        pg,
        [
            _event("600007.SH", source="akshare", cash="0.50"),
            _event("600007.SH", source="baostock", cash="0.40"),
        ],
    )

    observations = load_source_observations(pg, ["600007.SH"])
    per_source = observations[("600007.SH", EX_DATE, "cash_div")]

    assert sorted(per_source) == ["akshare", "baostock"]
    assert float(per_source["akshare"].cash_per_share) == 0.50
    assert float(per_source["baostock"].cash_per_share) == 0.40
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM corporate_event_source")
        rows = int(cur.fetchone()[0])
    assert rows == 2


def test_source_priority_is_the_documented_order() -> None:
    """裁决压过观测、主源压过备源——生效值的取舍规则要能一眼读出。"""
    assert SOURCE_PRIORITY == ("ruling", "akshare", "baostock")
    assert VENDOR_SOURCES == ("akshare", "baostock")


# ---- 验收 4：同日多笔方案不得按笔覆盖（603259.SH 2025-05-21 的形状）----


def test_same_source_same_day_plans_add_up_instead_of_overwriting(
    pg: psycopg.Connection,
) -> None:
    """同源同除息日的两笔分红 = 当日总额，谁后写都不决定复权因子掉多少。"""
    result = store_events(
        pg,
        [
            _event("603259.SH", cash="0.981690"),
            _event("603259.SH", cash="0.350000"),
        ],
    )

    assert _effective(pg, "603259.SH")[0] == pytest.approx(1.33169)
    assert result.ledger_rows == 1  # 台账留的是当日总额，不是两行互相覆盖
    with pg.cursor() as cur:
        cur.execute(
            "SELECT cash_per_share FROM corporate_event_source "
            "WHERE symbol = '603259.SH' AND source = 'akshare'"
        )
        assert float(cur.fetchone()[0]) == pytest.approx(1.33169)


def test_same_day_plan_merge_is_counted_not_silent() -> None:
    """合成必须留计数：吞掉一笔分红和吞掉一个源一样不可见。"""
    merged = merge_event_lists(
        {
            "akshare": [
                _event("603259.SH", cash="0.981690"),
                _event("603259.SH", cash="0.350000"),
                _event("603259.SH", date(2025, 9, 26), cash="0.350000"),
            ]
        }
    )

    assert merged.union_keys == 2
    assert merged.same_key_plans == 1
    total = {item.ex_date: float(item.cash_per_share) for item in merged.events}
    assert total[EX_DATE] == pytest.approx(1.33169)


def test_repeated_disclosure_of_one_plan_is_not_a_second_plan() -> None:
    """baostock 年报把同一方案返回两行：相加前按方案签名去重，0.8 不能变 1.6。

    票 58 实测 000028.SZ 2021-06-21、000029.SZ 2020-05-21——三个「双源分歧」全是这个形状，
    不是供应商口径差异。
    """
    merged = merge_event_lists(
        {
            "baostock": [
                _event("000028.SZ", source="baostock", cash="0.8"),
                _event("000028.SZ", source="baostock", cash="0.8"),
            ]
        }
    )

    assert [float(item.cash_per_share) for item in merged.events] == [0.8]
    assert merged.same_key_plans == 0
    assert merged.duplicate_observations == 1


def test_store_events_dedupes_repeated_rows_before_writing_the_ledger(
    pg: psycopg.Connection,
) -> None:
    """落库面同样去重：台账里那天的总额是 0.8，不是重复披露累加出来的 1.6。"""
    result = store_events(
        pg,
        [_event("000028.SZ", cash="0.8"), _event("000028.SZ", cash="0.8")],
    )

    assert _effective(pg, "000028.SZ")[0] == pytest.approx(0.8)
    assert result.ledger_rows == 1


def test_ruling_beats_every_vendor_and_survives_reingest(pg: psycopg.Connection) -> None:
    """两源分红表都漏记的同日特别分红，只能由裁决落库；重抓不得翻案。"""
    first = store_events(
        pg,
        [
            _event("603259.SH", source="akshare", cash="0.981690"),
            _event("603259.SH", source="baostock", cash="0.981690"),
        ],
    )
    assert _effective(pg, "603259.SH") == (pytest.approx(0.98169), "akshare")
    assert first.changed_dates_by_symbol == {"603259.SH": [EX_DATE]}

    store_ruling(
        pg,
        EventRuling(
            symbol="603259.SH",
            ex_date=EX_DATE,
            event_type="cash_div",
            cash_per_share=Decimal("1.33169"),
            reason="年度分红 10 派 9.8169 + 特别分红 10 派 3.5 同日除息，两源分红表只披露前者",
            evidence="巨潮资讯 603259 2025-05-15 实施方案公告（2024年报 + 2025一季报）",
        ),
    )
    assert _effective(pg, "603259.SH") == (pytest.approx(1.33169), "ruling")

    # 日终重抓：供应商又写回 0.98169，生效值必须仍是裁决值
    again = store_events(pg, [_event("603259.SH", source="akshare", cash="0.981690")])
    assert _effective(pg, "603259.SH") == (pytest.approx(1.33169), "ruling")
    # 生效值没动就不许报变更：重算区间以生效值为基准，拿观测当基准会天天虚报这一天
    assert again.changed_dates_by_symbol == {}


def test_adjudicated_divergence_is_recorded_but_not_blocking(pg: psycopg.Connection) -> None:
    """裁决过的分歧：清单里查得到（留痕），门禁不再天天报错（已结案）。"""
    store_events(
        pg,
        [
            _event("603260.SH", source="akshare", cash="0.981690"),
            _event("603260.SH", source="baostock", cash="0.350000"),
        ],
    )
    assert check_event_conflicts(pg).ok is False

    store_ruling(
        pg,
        EventRuling(
            symbol="603260.SH",
            ex_date=EX_DATE,
            event_type="cash_div",
            cash_per_share=Decimal("1.33169"),
            reason="同日两笔分红，取官方披露合计",
            evidence="巨潮资讯实施方案公告",
        ),
    )

    check = check_event_conflicts(pg)
    assert check.ok is True
    assert "已裁决" in check.detail
    assert list_conflicts(pg) == []
    assert len(list_conflicts(pg, include_adjudicated=True)) == 1


def test_confirm_no_events_ruling_clears_the_coverage_gate(pg: psycopg.Connection) -> None:
    """「查过披露确实不分红」与「没数据当没事件」必须是两种状态。"""
    store_events(pg, [_event("600016.SH", source="akshare")])
    blocked = check_event_symbol_coverage(pg, ["600016.SH", "688981.SH"])
    assert blocked.ok is False and "未裁决" in blocked.detail

    store_ruling(
        pg,
        EventRuling(
            symbol="688981.SH",
            action=RULING_NO_EVENTS,
            reason="双源分红表 2007→今 0 笔，第三方披露亦无现金分红",
            evidence="巨潮资讯 688981 分红记录为空",
        ),
    )

    cleared = check_event_symbol_coverage(pg, ["600016.SH", "688981.SH"])
    assert cleared.ok is True
    assert "已裁决「确认无事件」" in cleared.detail


def test_ruling_action_validation() -> None:
    """标的级裁决不得带日期，事件级裁决必须带日期与类型。"""
    with pytest.raises(ValueError, match="ex_date"):
        EventRuling(symbol="600000.SH", action=RULING_NO_EVENTS, ex_date=EX_DATE, reason="x")
    with pytest.raises(ValueError, match="ex_date"):
        EventRuling(symbol="600000.SH", reason="x")


# ---- 验收 4 的落库面：裁决走 CLI，出处必须跟着进台账 ----


def test_adjudicate_cli_stores_the_ruling_and_clears_the_divergence(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 一次调用：写裁决 → 重算生效值 → 该标的未裁决分歧归零，退出码 0。"""
    monkeypatch.setattr(adjudicate_cli, "get_conn", _conn_ctx(pg))
    store_events(
        pg,
        [
            _event("603259.SH", source="akshare", cash="0.981690"),
            _event("603259.SH", source="baostock", cash="0.981690"),
        ],
    )

    code = adjudicate_cli.main(
        [
            "--symbol",
            "603259.SH",
            "--ex-date",
            EX_DATE.isoformat(),
            "--event-type",
            "cash_div",
            "--cash-per-share",
            "1.33169",
            "--reason",
            "同日特别分红两源分红表整笔漏记",
            "--evidence",
            "巨潮 2025-05-15 实施方案公告",
        ]
    )

    assert code == 0
    assert _effective(pg, "603259.SH") == (pytest.approx(1.33169), "ruling")
    with pg.cursor() as cur:
        cur.execute(
            "SELECT reason, evidence FROM corporate_event_ruling "
            "WHERE symbol = '603259.SH' AND ex_date = %s",
            (EX_DATE,),
        )
        reason, evidence = cur.fetchone()
    assert "漏记" in str(reason) and "巨潮" in str(evidence)
    assert list_conflicts(pg, symbols=["603259.SH"]) == []
    assert len(list_conflicts(pg, symbols=["603259.SH"], include_adjudicated=True)) == 1


def test_adjudicate_cli_confirm_no_events_is_symbol_level(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adjudicate_cli, "get_conn", _conn_ctx(pg))

    code = adjudicate_cli.main(
        [
            "--symbol",
            "688981.SH",
            "--confirm-no-events",
            "--reason",
            "上市至今未实施任何分红送转",
            "--evidence",
            "上交所公告检索人工核对",
        ]
    )

    assert code == 0
    assert no_event_symbols(pg) == {"688981.SH"}
    with pg.cursor() as cur:
        cur.execute(
            "SELECT ex_date, event_type FROM corporate_event_ruling WHERE symbol = '688981.SH'"
        )
        assert cur.fetchone() == (None, None)


def test_adjudicate_cli_refuses_an_event_ruling_without_a_date(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """缺日期/类型的参数错在落库之前就挡下（返回 1），不留半条裁决。"""
    monkeypatch.setattr(adjudicate_cli, "get_conn", _conn_ctx(pg))

    code = adjudicate_cli.main(
        [
            "--symbol",
            "603261.SH",
            "--cash-per-share",
            "1.0",
            "--reason",
            "x",
            "--evidence",
            "y",
        ]
    )

    assert code == 1
    assert list_conflicts(pg, symbols=["603261.SH"], include_adjudicated=True) == []


# ---- 验收 4 的固化规则：除息日残差 → 每股加回缺口 → 归因 ----


def _qfq_from_raw(raw: list[float], cash: dict[int, float]) -> pd.Series:
    """按「当日总收益 = (收 + 当日全部现金红利)/前收 − 1」反推一套前复权收盘序列。

    锚定最后一日 = 原始价（基准日选择只贡献共同乘性因子，不影响判定）。
    """
    days = _trading_days(TRADE_DATE, len(raw))
    values = [0.0] * len(raw)
    values[-1] = raw[-1]
    for idx in range(len(raw) - 2, -1, -1):
        values[idx] = values[idx + 1] * raw[idx] / (raw[idx + 1] + cash.get(idx + 1, 0.0))
    return pd.Series(values, index=days, dtype="float64")


# 603259.SH 真实原始收盘（data/daily/year=2025/symbol=603259.SH.parquet）
RAW_603259 = [61.36, 61.05, 62.66, 62.05]
EX_IDX_603259 = 3  # 2025-05-21 是本组最后一日，除息日在索引 2→3 之间生效


def test_qfq_residual_is_attributed_to_an_omitted_plan() -> None:
    """603259.SH 的形状：台账只有 0.98169，两源价格序列里还藏着同日特别分红 0.35。

    残差只有 0.56%，看收益率像是噪声；换算成每股加回额才暴露出「少了一笔红利」。
    """
    days = _trading_days(TRADE_DATE, len(RAW_603259))
    ex_day = days[-1]
    raw_closes = pd.Series(RAW_603259, index=days, dtype="float64")
    local = _qfq_from_raw(RAW_603259, {EX_IDX_603259: 0.98169})
    reference = _qfq_from_raw(RAW_603259, {EX_IDX_603259: 1.33169})

    verdict = compare_qfq_series(
        local,
        reference,
        min_days=3,
        raw_closes=raw_closes,
        ledger_cash={ex_day: 0.98169},
    )

    assert verdict["status"] == STATUS_MISMATCH
    assert [row["date"] for row in verdict["mismatches"]] == [ex_day.isoformat()]
    diagnosis = verdict["mismatches"][0]["diagnosis"]
    assert diagnosis["cause"] == CAUSE_PLAN_OMITTED
    assert diagnosis["gap_per_share"] == pytest.approx(0.3375, abs=0.02)
    assert diagnosis["expected_cash"] == pytest.approx(1.33169, abs=0.02)


def test_residual_without_any_ledger_event_is_missing_event_not_noise() -> None:
    """同日缺口成立、但该日无事件记录 ⇒ 归因为事件缺失，不能算 vendor 噪声。"""
    days = _trading_days(TRADE_DATE, len(RAW_603259))
    verdict = compare_qfq_series(
        _qfq_from_raw(RAW_603259, {EX_IDX_603259: 0.0}),
        _qfq_from_raw(RAW_603259, {EX_IDX_603259: 1.33169}),
        min_days=3,
        raw_closes=pd.Series(RAW_603259, index=days, dtype="float64"),
        ledger_cash={},
    )

    assert verdict["mismatches"][0]["diagnosis"]["cause"] == CAUSE_EVENT_MISSING


def test_sub_tolerance_residual_is_flagged_as_noise_still_needs_ruling() -> None:
    """缺口小于 0.5 分/股才允许说是口径级噪声，且文案仍要求人工确认。"""
    series = _qfq_from_raw(RAW_603259, {EX_IDX_603259: 1.33169})

    verdict = diagnose_residual(
        local_prev=float(series.iloc[-2]),
        local_close=float(series.iloc[-1]),
        reference_prev=float(series.iloc[-2]) * 1.00001,
        reference_close=float(series.iloc[-1]),
        raw_close=RAW_603259[-1],
        ledger_cash=1.33169,
    )

    assert verdict["cause"] == CAUSE_NOISE
    assert abs(verdict["gap_per_share"]) < ADD_BACK_TOL


def test_comparison_without_raw_prices_still_reports_the_mismatch() -> None:
    """没给原始价就只做判定，不硬凑归因——宁缺毋滥，也不回退成「通过」。"""
    verdict = compare_qfq_series(
        _qfq_from_raw(RAW_603259, {EX_IDX_603259: 0.98169}),
        _qfq_from_raw(RAW_603259, {EX_IDX_603259: 1.33169}),
        min_days=3,
    )

    assert verdict["status"] == STATUS_MISMATCH
    assert "diagnosis" not in verdict["mismatches"][0]


def test_ledger_cash_sums_same_day_plans() -> None:
    """现金红利是「当日全部方案合计」——按笔覆盖会把 1.33169 读成 0.35。"""
    cash = ledger_cash_by_date(
        [
            _event("603259.SH", ex_date=EX_DATE, cash="0.98169"),
            _event("603259.SH", ex_date=EX_DATE, cash="0.35"),
            _event("603259.SH", ex_date=EX_DATE, event_type="transfer"),
        ]
    )

    assert cash == {EX_DATE: pytest.approx(1.33169)}


# ---- 验收 3：事件新鲜度门禁 ----


def test_single_stale_source_is_reported_not_blocked(pg: psycopg.Connection) -> None:
    """两家分红表发布节奏不同：单源落后要看得见，但每天都要报警就没人看了。"""
    days = _trading_days(TRADE_DATE, 30)
    _seed_calendar(pg, days)
    store_events(pg, [_event("600010.SH", days[-25], source="akshare")])
    store_events(pg, [_event("600011.SH", days[-1], source="baostock")])

    check = check_event_source_lag(pg, TRADE_DATE, max_lag_days=20)

    assert check.ok is True
    assert "akshare" in check.detail and "落后 24" in check.detail
    assert "不卡" in check.detail


def test_all_sources_stale_blocks(pg: psycopg.Connection) -> None:
    """全部在档源都落后 ⇒ 事件台账整体不新鲜，最近一轮分红可能整段缺失。"""
    days = _trading_days(TRADE_DATE, 30)
    _seed_calendar(pg, days)
    store_events(pg, [_event("600010.SH", days[-25], source="akshare")])
    store_events(pg, [_event("600011.SH", days[-23], source="baostock")])

    check = check_event_source_lag(pg, TRADE_DATE, max_lag_days=20)

    assert check.ok is False
    assert "整体不新鲜" in check.detail


def test_ledger_missing_a_source_blocks(pg: psycopg.Connection) -> None:
    """台账只剩一个源＝对账丢了另一只眼睛，票 58 前正是这个形状。"""
    days = _trading_days(TRADE_DATE, 10)
    _seed_calendar(pg, days)
    store_events(pg, [_event("600011.SH", days[-1], source="baostock")])

    check = check_event_source_lag(pg, TRADE_DATE, max_lag_days=20)

    assert check.ok is False
    assert "缺源 akshare" in check.detail


def test_source_lag_gate_passes_when_both_sources_are_fresh(pg: psycopg.Connection) -> None:
    days = _trading_days(TRADE_DATE, 10)
    _seed_calendar(pg, days)
    store_events(pg, [_event("600012.SH", days[-2], source="akshare")])
    store_events(pg, [_event("600013.SH", days[-1], source="baostock")])

    check = check_event_source_lag(pg, TRADE_DATE, max_lag_days=20)

    assert check.ok is True
    assert "落后 1 交易日" in check.detail


def test_empty_ledger_is_not_a_pass(pg: psycopg.Connection) -> None:
    """台账空 ⇒ 判不了新鲜度，不能当作通过。"""
    check = check_event_source_lag(pg, TRADE_DATE)

    assert check.ok is False
    assert "无法按源判定" in check.detail


def test_uncovered_calendar_is_not_a_pass(pg: psycopg.Connection) -> None:
    """日历没覆盖到检查日 ⇒ 落后多少判不了，只能失败关闭。"""
    days = _trading_days(TRADE_DATE - timedelta(days=120), 6)
    _seed_calendar(pg, days)
    store_events(pg, [_event("600014.SH", days[-1], source="akshare")])

    check = check_event_source_lag(pg, TRADE_DATE, max_lag_days=20)

    assert check.ok is False
    assert "无法判定" in check.detail


def test_conflict_gate_blocks_until_adjudicated(pg: psycopg.Connection) -> None:
    store_events(
        pg,
        [
            _event("600015.SH", source="akshare", cash="0.50"),
            _event("600015.SH", source="baostock", cash="0.30"),
        ],
    )

    failed = check_event_conflicts(pg)

    assert failed.ok is False
    assert "1 条分歧" in failed.detail and "600015.SH" in failed.detail

    with pg.cursor() as cur:
        cur.execute(
            "UPDATE corporate_event_source SET cash_per_share = 0.50 "
            "WHERE symbol = '600015.SH' AND source = 'baostock'"
        )

    assert check_event_conflicts(pg).ok is True


def test_zero_event_symbols_are_listed_for_adjudication(pg: psycopg.Connection) -> None:
    """有 bar 没事件的标的必须点名，不接受「没数据当没事件」。"""
    store_events(pg, [_event("600016.SH", source="akshare")])

    check = check_event_symbol_coverage(pg, ["600016.SH", "688981.SH"])

    assert check.ok is False
    assert "688981.SH" in check.detail
    assert "确认不分红" in check.detail
    assert check.coverage == pytest.approx(0.5)


def test_gap_scan_counts_but_never_blocks(pg: psycopg.Connection, tmp_path: Path) -> None:
    """除息形态缺口只报告：票面判据在真数据上假阳性 1,644:29，卡它会把真问题淹掉。"""
    days = _trading_days(TRADE_DATE, 12)
    _seed_calendar(pg, days)
    closes = [10.0] * len(days)
    closes[-3] = 9.70
    root = tmp_path / "daily" / f"year={days[0].year}"
    root.mkdir(parents=True)
    pd.DataFrame({"date": pd.to_datetime(days), "close": closes}).to_parquet(
        root / "symbol=600017.SH.parquet", index=False
    )

    check = check_dividend_gap_scan(pg, tmp_path, TRADE_DATE, symbols=["600017.SH"], lookback=10)

    assert check.ok is True
    assert "1 个除息形态下跌日" in check.detail
    assert "0 个有 corporate_event 除息事件" in check.detail
    assert "1 个没有" in check.detail

    store_events(pg, [_event("600017.SH", days[-3], source="akshare", cash="0.30")])
    backed = check_dividend_gap_scan(pg, tmp_path, TRADE_DATE, symbols=["600017.SH"], lookback=10)

    assert "1 个有 corporate_event 除息事件" in backed.detail


def test_check_events_family_is_fail_closed(pg: psycopg.Connection, tmp_path: Path) -> None:
    days = _trading_days(TRADE_DATE, 10)
    _seed_calendar(pg, days)
    store_events(pg, [_event("600018.SH", days[-1], source="akshare")])
    store_events(pg, [_event("600019.SH", days[-1], source="baostock")])

    checks = check_events(pg, tmp_path, TRADE_DATE, universe=["600018.SH"])

    assert [check.name for check in checks] == [
        "events_lag",
        "events_conflicts",
        "events_coverage",
        "events_gap_scan",
    ]
    assert all(check.ok for check in checks)

    with pg.cursor() as cur:
        cur.execute("TRUNCATE corporate_event_source")

    assert any(
        check.name == "events_lag" and not check.ok
        for check in check_events(pg, tmp_path, TRADE_DATE, universe=["600018.SH"])
    )


def test_daily_chain_gate_runs_only_the_blocking_checks(pg: psycopg.Connection) -> None:
    """日链只跑卡人的三项：缺口扫描要逐标的读 parquet，留在 CLI 的信息项不进链路。"""
    days = _trading_days(TRADE_DATE, 10)
    _seed_calendar(pg, days)
    store_events(pg, [_event("600090.SH", days[-1], source="akshare")])

    checks = run_event_gate(pg, Path("data"), TRADE_DATE, universe=["600090.SH"])

    assert [check.name for check in checks] == [
        "events_lag",
        "events_conflicts",
        "events_coverage",
    ]


def test_daily_chain_marks_the_run_warn_on_stale_events(pg: psycopg.Connection) -> None:
    """门禁必须挂进日终主链：事件落后当天就把 cross_check 记成 warn，而不是等锚点归因。"""
    days = _trading_days(TRADE_DATE, 30)
    _seed_calendar(pg, days)
    store_events(pg, [_event("600091.SH", days[-25], source="akshare")])

    detail = DefaultBackend(pg, Path("data")).cross_check(
        PipelineContext(trade_date=TRADE_DATE, data_snapshot_date=TRADE_DATE)
    )

    assert detail["calendar_gaps"] == 0
    assert detail["warn"] is True
    lag = next(item for item in detail["event_gate"] if item["name"] == "events_lag")
    assert lag["ok"] is False and "落后 24" in lag["detail"]


# ---- 验收 1/2 的入库脚本面：降级要响、退出码可判 ----


def _conn_ctx(pg: psycopg.Connection):
    @contextlib.contextmanager
    def _get_conn() -> Iterator[psycopg.Connection]:
        yield pg

    return _get_conn


def _summary(records: list[Any], conflicts: list[Any], *, universe: int | None = None) -> dict:
    """票 59 之后 summarize 还要带分片上下文，这里给单票行为测试补上一次性默认值。"""
    return ingest_cli.summarize(
        records,
        conflicts,
        universe=universe if universe is not None else len(records),
        elapsed=0.0,
        health=ingest_cli.SourceHealth(),
        aborted=None,
        progress={"counts": {}},
    )


def test_ingest_symbol_degrades_loudly_and_stores_the_survivor(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一源挂掉只降级不静默：失败源进 record.failures，另一源照落台账。"""
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak = SimpleNamespace(fetch_events=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("断网")))
    bs = SimpleNamespace(
        fetch_events=lambda *a, **k: _frame(
            "600020.SH", "baostock", [(EX_DATE, "cash_div", "0.40")]
        )
    )

    record = ingest_cli.ingest_symbol(
        "600020.SH", date(2007, 1, 1), TRADE_DATE, "auto", ak=ak, bs=bs
    )
    summary = _summary([record], record.conflicts)

    assert list(record.failures) == ["akshare"]
    assert record.written == 1
    assert record.sources == ["baostock"]
    assert summary["degraded_sources"][0]["akshare"].startswith("RuntimeError")
    assert ingest_cli.exit_code(summary, 0) & ingest_cli.EXIT_FETCH_FAILED


def test_ingest_symbol_writes_every_source_observation_to_the_ledger(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """入库脚本落台账的是逐源观测，不是选出来的生效值。

    只写赢家会把分歧的另一半抹掉：台账上单源 ⇒ `list_conflicts` 永远干净、逐源新鲜度只能量到
    一个源，票 58 实测 000028.SZ 修前台账只剩 akshare 一行。
    """
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak_frame = _frame("600023.SH", "akshare", [(EX_DATE, "cash_div", "0.50")])
    bs_frame = _frame("600023.SH", "baostock", [(EX_DATE, "cash_div", "0.30")])
    ak = SimpleNamespace(fetch_events=lambda *a, **k: ak_frame)
    bs = SimpleNamespace(fetch_events=lambda *a, **k: bs_frame)

    record = ingest_cli.ingest_symbol(
        "600023.SH", date(2007, 1, 1), TRADE_DATE, "auto", ak=ak, bs=bs
    )

    per_source = load_source_observations(pg, ["600023.SH"])[("600023.SH", EX_DATE, "cash_div")]
    assert sorted(per_source) == ["akshare", "baostock"]
    assert float(per_source["baostock"].cash_per_share) == pytest.approx(0.30)
    assert _effective(pg, "600023.SH") == (0.50, "akshare")
    assert [(c.symbol, c.observed) for c in record.conflicts] == [
        ("600023.SH", {"akshare": 0.5, "baostock": 0.3})
    ]


def test_ingest_symbol_raises_when_every_source_fails(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    dead = SimpleNamespace(fetch_events=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("断网")))

    with pytest.raises(RuntimeError, match="全部失败"):
        ingest_cli.ingest_symbol(
            "600021.SH", date(2007, 1, 1), TRADE_DATE, "auto", ak=dead, bs=dead
        )


def test_conflicts_alone_push_the_exit_code_to_two(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """分歧清单非空 ⇒ 退出码非 0（2），且清单本身可复现地写进汇总。"""
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak = SimpleNamespace(
        fetch_events=lambda *a, **k: _frame("600022.SH", "akshare", [(EX_DATE, "cash_div", "0.50")])
    )
    bs = SimpleNamespace(
        fetch_events=lambda *a, **k: _frame(
            "600022.SH", "baostock", [(EX_DATE, "cash_div", "0.30")]
        )
    )

    record = ingest_cli.ingest_symbol(
        "600022.SH", date(2007, 1, 1), TRADE_DATE, "auto", ak=ak, bs=bs
    )
    summary = _summary([record], record.conflicts)

    assert record.conflicts and not record.failures
    assert summary["conflict_count"] == 1
    assert summary["symbols_with_conflicts"] == 1
    assert summary["source_priority"] == ["ruling", "akshare", "baostock"]
    assert summary["conflicts"][0]["observed"] == {"akshare": 0.5, "baostock": 0.3}
    assert ingest_cli.exit_code(summary, 0) == ingest_cli.EXIT_CONFLICT
    assert _effective(pg, "600022.SH") == (0.50, "akshare")


def test_summary_reports_the_final_conflict_state_not_the_per_symbol_snapshot(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跑中被裁决掉的分歧不得还赖在汇总里：清单与退出码都跟库里的终态走。

    长一次全市场要几十分钟，人不可能等它跑完才裁决；按逐票快照报错会让一次正常收尾的
    重抓为早已解决的问题退出非 0（票 58 实测：14 项分歧里 3 项在跑中已裁决）。
    """
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak_frame = _frame("600024.SH", "akshare", [(EX_DATE, "cash_div", "0.50")])
    bs_frame = _frame("600024.SH", "baostock", [(EX_DATE, "cash_div", "0.30")])
    ak = SimpleNamespace(fetch_events=lambda *a, **k: ak_frame)
    bs = SimpleNamespace(fetch_events=lambda *a, **k: bs_frame)

    record = ingest_cli.ingest_symbol(
        "600024.SH", date(2007, 1, 1), TRADE_DATE, "auto", ak=ak, bs=bs
    )
    assert len(record.conflicts) == 1  # 抓取当时的快照确实有一条

    store_ruling(
        pg,
        EventRuling(
            symbol="600024.SH",
            ex_date=EX_DATE,
            event_type="cash_div",
            cash_per_share=Decimal("0.30"),
            reason="巨潮公告口径每股 0.30，akshare 少记一笔中期分红",
            evidence="巨潮 webapi p_sysapi1139 scode=600024",
        ),
    )
    summary = _summary([record], list_conflicts(pg, symbols=["600024.SH"]))

    assert summary["conflict_count"] == 0
    assert summary["conflicts"] == []
    assert ingest_cli.exit_code(summary, 0) == 0
    assert _effective(pg, "600024.SH") == (pytest.approx(0.30), "ruling")


# ---- 验收 1 的源可用性：baostock 会话过期要重登，不能让整批标的退化成单源 ----


def _rs(*, error_code: str, fields: list[str] | None = None, rows: list[list[str]] | None = None):
    """baostock 结果集替身：error_code 定成败，next() 走完 rows。"""
    rs = MagicMock()
    rs.error_code = error_code
    rs.error_msg = "" if error_code == "0" else "用户未登录"
    rs.fields = fields or []
    rs.next.side_effect = [True] * len(rows or []) + [False]
    rs.get_row_data.side_effect = list(rows or [])
    return rs


_DIV_FIELDS = [
    "dividOperateDate",
    "dividCashPsBeforeTax",
    "dividStocksPs",
    "dividReserveToStockPs",
    "dividPlanAnnounceDate",
]


@contextlib.contextmanager
def _fake_bs(query_side_effect: list):
    """替身 baostock 网络面：login 恒成功，query_dividend_data 按给定结果集依次返回。"""
    login = MagicMock(return_value=MagicMock(error_code="0", error_msg=""))
    query = MagicMock(side_effect=query_side_effect)
    with (
        patch("quant.data.ingestion.baostock_adapter.bs.login", login),
        patch("quant.data.ingestion.baostock_adapter.bs.query_dividend_data", query),
    ):
        yield login, query


def test_expired_baostock_session_relogs_instead_of_degrading_the_batch() -> None:
    """10001001 是本地登录态比服务端会话活得更久：重置后重试一次即可，别当成源故障。"""
    adapter = BaostockAdapter(min_interval=0.0)
    good = _rs(
        error_code="0",
        fields=_DIV_FIELDS,
        rows=[["2024-06-14", "0.500000", "0", "0", "2024-05-20"]],
    )
    with _fake_bs([_rs(error_code="10001001"), good]) as (login, query):
        frame = adapter.fetch_events("600020.SH", date(2024, 1, 1), date(2024, 12, 31))

    assert frame["cash_per_share"].tolist() == [0.5]
    assert query.call_count == 2
    assert login.call_count == 2


def test_baostock_session_relogin_is_attempted_once_only() -> None:
    """重登后依旧过期 ⇒ 报错给调用方，不能把整夜的预算耗在同一个死会话上。"""
    adapter = BaostockAdapter(min_interval=0.0)
    with (
        _fake_bs([_rs(error_code="10001001"), _rs(error_code="10001001")]) as (_, query),
        pytest.raises(RuntimeError, match="10001001"),
    ):
        adapter.fetch_events("600020.SH", date(2024, 1, 1), date(2024, 12, 31))

    assert query.call_count == 2


def test_other_baostock_query_error_is_not_mistaken_for_session_expiry() -> None:
    """只有 10001001 值得重登：其他错误码重试只是多付一次限速等待。"""
    adapter = BaostockAdapter(min_interval=0.0)
    with (
        _fake_bs([_rs(error_code="10004003")]) as (_, query),
        pytest.raises(RuntimeError, match="10004003"),
    ):
        adapter.fetch_events("600020.SH", date(2024, 1, 1), date(2024, 12, 31))

    assert query.call_count == 1


# ---- 验收 6：血缘读得回来，"重算过了" 才在库里可查 ----


def test_factor_lineage_survives_a_real_jsonb_roundtrip(pg: psycopg.Connection) -> None:
    """`get_factor_lineage` 在真库上必崩过：jsonb 列 psycopg3 已解成 dict，它又 `json.loads` 一次。

    票 15 的用例给 cursor 替身喂的是字符串，所以这个 TypeError 一直藏着，直到票 58 要求
    「重算前先取同快照日的旧血缘」才撞出来——那天 `factor_lineage` 里已有当日那行，
    23 个因子全部在循环第一步挂掉，一个值都没重算。
    """
    record_factor_lineage(
        pg,
        FactorLineage(
            factor_name="momentum_20",
            factor_version=3,
            data_snapshot_date=TRADE_DATE,
            preprocess_params={"steps": ["winsorize", "neutralize"]},
            compute_params={"window": 20, "history_days": 250},
            input_hash="old-input-hash",
            output_hash="old-output-hash",
        ),
    )

    lineage = get_factor_lineage(pg, "momentum_20", TRADE_DATE)

    assert lineage is not None
    assert lineage.factor_version == 3
    assert lineage.preprocess_params == {"steps": ["winsorize", "neutralize"]}
    assert lineage.compute_params == {"window": 20, "history_days": 250}
    assert lineage.input_hash == "old-input-hash"


def test_strategy_lineage_survives_a_real_jsonb_roundtrip(pg: psycopg.Connection) -> None:
    """`get_strategy_lineage` 读的是同一族 jsonb 列，重放路径上会撞同一个崩点。"""
    record_strategy_lineage(
        pg,
        StrategyLineage(
            strategy_name="票58血缘探针",
            strategy_version=1,
            data_snapshot_date=TRADE_DATE,
            factor_versions={"momentum_20": 3},
            params={"top_n": 20},
            seed=7,
            input_hash="s-input-hash",
            output_hash="s-output-hash",
        ),
    )

    lineage = get_strategy_lineage(pg, "票58血缘探针", 1)

    assert lineage is not None
    assert lineage.factor_versions == {"momentum_20": 3}
    assert lineage.params == {"top_n": 20}
    assert lineage.seed == 7
    assert lineage.data_snapshot_date == TRADE_DATE


# ---- 验收 7：脏工作树必须在版本号里留标记 ----


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_dirty_worktree_version_carries_a_source_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """票 55 的两份报告都写 741fb85 却对应几百个未提交改动：脏树必须带上能区分代码的指纹。"""
    repo = tmp_path / "repo"
    (repo / "quant" / "core").mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "quant" / "core" / "version.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    sha = _git(repo, "rev-parse", "--short", "HEAD")

    monkeypatch.setattr("quant.core.version.ROOT", repo)
    source_fingerprint.cache_clear()

    assert code_version() == sha
    assert version_detail()["dirty"] is False

    (repo / "quant" / "core" / "version.py").write_text("VALUE = 2\n", encoding="utf-8")
    source_fingerprint.cache_clear()
    dirty_one = code_version()

    assert dirty_one is not None and dirty_one.startswith(f"{sha}+dirty-")

    (repo / "quant" / "core" / "version.py").write_text("VALUE = 3\n", encoding="utf-8")
    source_fingerprint.cache_clear()
    dirty_two = code_version()

    assert dirty_one != dirty_two
    detail = version_detail()
    assert detail["dirty"] is True and detail["sha"] == sha
    assert str(detail["source_fingerprint"]) in str(detail["code_version"])

    (repo / "notes.md").write_text("x\n", encoding="utf-8")
    source_fingerprint.cache_clear()

    assert code_version() == dirty_two  # 未跟踪的文档不参与指纹，只有源码改动才换版本
