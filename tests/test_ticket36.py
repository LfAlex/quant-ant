"""票 36 测试：次日确认规则层（条件生成 → 次日回填 → 命中率）。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.pipeline import SOFT_FAILURE, STEP_NAMES
from quant.strategy.config import (
    ConfirmRules,
    StrategyConfig,
    StrategyConfigError,
    validate_strategy_config,
)
from quant.strategy.confirm import (
    InsufficientHistoryError,
    confirm_payload,
    derive_conditions,
    evaluate_conditions,
    generate_confirm_rows,
    next_day_outcomes,
    process_confirm_day,
    save_confirm_rows,
    summarize_confirm_rows,
)
from quant.strategy.engine import Signal
from quant.strategy.factory import factory_configs

# ---- 配置校验：打板/短线必须带确认规则 ----


def _short_term_config(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": "短线测试",
        "style": "short_term",
        "factors": [{"name": "momentum_20", "weight": 1.0}],
    }
    data.update(overrides)
    return data


def test_short_term_requires_confirm_rules() -> None:
    errors = validate_strategy_config(_short_term_config())
    assert any("confirm" in error for error in errors)

    valid = _short_term_config(confirm={"open_gap_bounds": [-0.02, 0.07]})
    assert validate_strategy_config(valid) == []

    with pytest.raises(StrategyConfigError):
        StrategyConfig.from_dict(_short_term_config(confirm={"open_gap_bounds": [0.1, -0.1]}))


def test_factory_short_term_configs_have_confirm_rules() -> None:
    short = [config for config in factory_configs() if config.style == "short_term"]
    assert {config.name for config in short} == {"涨停洗盘", "趋势跌停反包", "RPS 动量突破"}
    for config in short:
        assert config.confirm is not None
        assert config.confirm.min_history_samples >= 1
    for config in factory_configs():
        if config.style == "swing":
            assert config.confirm is None


def test_pipeline_confirm_step_position() -> None:
    names = list(STEP_NAMES)
    assert names.index("publish") < names.index("confirm") < names.index("hit_tracking")
    assert "confirm" in SOFT_FAILURE


# ---- 条件统计 ----


def _planted_history(seed: int = 36) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    size = 160
    gaps = rng.uniform(-0.06, 0.10, size)
    money = rng.uniform(0.1, 4.0, size)
    returns = rng.normal(-0.004, 0.012, size)
    good = (gaps >= 0.0) & (gaps <= 0.035) & (money >= 1.2)
    returns[good] += 0.03
    return pd.DataFrame(
        {
            "trade_date": pd.bdate_range("2026-01-01", periods=size).date,
            "next_date": pd.bdate_range("2026-01-02", periods=size).date,
            "symbol": "600000.SH",
            "open_gap": gaps,
            "money_rate": money,
            "next_return": returns,
            "intraday_hold": True,
        }
    )


def test_derive_conditions_from_history_stats() -> None:
    rules = ConfirmRules(min_history_samples=20, hit_rate_floor=0.5)
    condition, stats = derive_conditions(_planted_history(), rules)

    assert rules.open_gap_bounds[0] <= condition.open_gap_range[0]
    assert condition.open_gap_range[1] <= rules.open_gap_bounds[1]
    assert rules.money_rate_bounds[0] <= condition.money_rate_min
    assert stats["sample_n"] >= rules.min_history_samples
    assert stats["sample_n"] == int(
        (
            _planted_history()["open_gap"].between(*condition.open_gap_range)
            & (_planted_history()["money_rate"] >= condition.money_rate_min)
        ).sum()
    )
    assert stats["hit_rate"] > stats["base_hit_rate"]
    assert stats["meets_floor"] is True
    assert stats["hit_definition"] == "next_return > 0"
    assert stats["as_of"] is not None


def test_derive_conditions_rejects_insufficient_history() -> None:
    with pytest.raises(InsufficientHistoryError):
        derive_conditions(_planted_history().head(5), ConfirmRules(min_history_samples=20))


# ---- 次日行情 → 实现值 ----


def _prices() -> pd.DataFrame:
    dates = pd.bdate_range("2026-01-05", periods=4)
    return pd.DataFrame(
        [
            {
                "date": dates[0].date(),
                "symbol": "600000.SH",
                "qfq_open": 10.0,
                "qfq_close": 10.0,
                "amount": 1_000.0,
            },
            {
                "date": dates[1].date(),
                "symbol": "600000.SH",
                "qfq_open": 10.2,
                "qfq_close": 10.5,
                "amount": 1_500.0,
            },
            {
                "date": dates[2].date(),
                "symbol": "600000.SH",
                "qfq_open": 10.6,
                "qfq_close": 10.1,
                "amount": 900.0,
            },
            {
                "date": dates[3].date(),
                "symbol": "600000.SH",
                "qfq_open": 10.0,
                "qfq_close": 9.9,
                "amount": 800.0,
            },
        ]
    )


def test_next_day_outcomes_and_evaluation() -> None:
    frame = _prices()
    signals = pd.DataFrame({"trade_date": [frame["date"].iloc[0]], "symbol": ["600000.SH"]})
    outcomes = next_day_outcomes(signals, frame)
    assert len(outcomes) == 1
    row = outcomes.iloc[0]
    assert row["open_gap"] == pytest.approx(0.02)
    assert row["money_rate"] == pytest.approx(1.5)
    assert row["next_return"] == pytest.approx(0.05)
    assert bool(row["intraday_hold"]) is True

    conditions = {
        "open_gap_range": [0.0, 0.04],
        "money_rate_min": 1.2,
        "intraday_confirm": True,
    }
    realized = evaluate_conditions(row.to_dict(), conditions)
    assert realized["passed"] is True
    assert realized["hit"] is True
    assert realized["conditional_hit"] is True

    failed = evaluate_conditions(
        row.to_dict(),
        {"open_gap_range": [0.03, 0.05], "money_rate_min": 1.2, "intraday_confirm": True},
    )
    assert failed["passed"] is False
    assert failed["hit"] is True
    assert failed["conditional_hit"] is False


# ---- 30 个交易日：生成 → 次日回填 → 命中率 ----


def _synthetic_market(days: int = 52, seed: int = 36) -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2026-01-05", periods=days)
    rows: list[dict[str, Any]] = []
    for day in dates:
        gap = float(rng.uniform(-0.05, 0.08))
        intraday = float(rng.normal(0.0, 0.02))
        open_price = 10.0
        close_price = open_price * (1 + intraday)
        rows.append(
            {
                "date": day.date(),
                "symbol": "600000.SH",
                "qfq_open": open_price * (1 + gap),
                "qfq_close": close_price,
                "amount": float(rng.uniform(500, 2500)),
            }
        )
    prices = pd.DataFrame(rows)
    signals = pd.DataFrame(
        {
            "trade_date": [day.date() for day in dates[:-1]],
            "symbol": ["600000.SH"] * (len(dates) - 1),
        }
    )
    return prices, signals


class _FakeCursor:
    def __init__(self, conn: _FakeConfirmConn) -> None:
        self.conn = conn
        self._rows: list[tuple[Any, ...]] = []
        self.rowcount = 0

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        self._rows = []
        self.rowcount = 0
        text = " ".join(sql.split())
        if "FROM strategy_signal" in text:
            strategy_id, start, end = params
            self._rows = [
                (signal_day, symbol)
                for (signal_day, sid, symbol) in sorted(self.conn.signals)
                if sid == strategy_id and start <= signal_day <= end
            ]
        elif "FROM next_day_confirm" in text and "realized IS NULL" in text:
            strategy_id, start, end = params
            self._rows = [
                (key[0], key[2], json.dumps(row["conditions"]))
                for key, row in sorted(self.conn.confirms.items())
                if key[1] == strategy_id and start <= key[0] <= end and row["realized"] is None
            ]
        elif "UPDATE next_day_confirm" in text:
            realized, signal_date, strategy_id, symbol = params
            row = self.conn.confirms[(signal_date, strategy_id, symbol)]
            row["realized"] = json.loads(realized)
            self.rowcount = 1
        elif "INSERT INTO next_day_confirm" in text:
            signal_date, strategy_id, symbol, reasons, conditions, stats = params
            self.conn.confirms[(signal_date, strategy_id, symbol)] = {
                "candidate_reason": json.loads(reasons),
                "conditions": json.loads(conditions),
                "stats": json.loads(stats),
                "realized": None,
            }
            self.rowcount = 1
        else:
            raise AssertionError(f"未预期的 SQL：{text}")

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None


class _FakeConfirmConn:
    def __init__(self) -> None:
        self.signals: set[tuple[date, int, str]] = set()
        self.confirms: dict[tuple[date, int, str], dict[str, Any]] = {}

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)


def _confirm_config() -> StrategyConfig:
    return StrategyConfig.from_dict(
        _short_term_config(
            name="确认回填测试",
            confirm={
                "min_history_samples": 10,
                "lookback_days": 60,
                "open_gap_bounds": [-0.05, 0.08],
                "money_rate_bounds": [0.2, 3.0],
            },
        )
    )


def test_thirty_days_generate_and_backfill() -> None:
    prices, signals = _synthetic_market()
    conn = _FakeConfirmConn()
    config = _confirm_config()
    strategy_id = 11
    for row in signals.itertuples(index=False):
        conn.signals.add((row.trade_date, strategy_id, str(row.symbol)))

    by_symbol = {
        day: [str(symbol)]
        for day, symbol in zip(signals["trade_date"], signals["symbol"], strict=True)
    }
    generate_days = list(prices["date"].iloc[20:50])
    backfilled = 0
    generated = 0
    for day in generate_days:
        generated += int(conn.confirms.get((day, strategy_id, "600000.SH")) is None)
        signal_list = [
            Signal(
                trade_date=day,
                symbol=symbol,
                rank=1,
                score=1.0,
                weight=1.0,
                factor_contributions={},
                reason_codes=["涨停"],
            )
            for symbol in by_symbol.get(day, [])
        ]
        detail = process_confirm_day(
            conn,  # type: ignore[arg-type]
            trade_date=day,
            strategies=[(strategy_id, config.name, config)],
            signals_by_strategy={strategy_id: signal_list},
            prices=prices,
        )
        backfilled += detail["backfilled"][config.name]
        assert detail["failures"] == {}

    assert generated == 30
    assert backfilled == 29  # 最后一天没有次日行情，留在待确认
    confirmed = [row for row in conn.confirms.values() if row["realized"] is not None]
    assert len(confirmed) == 29
    for row in confirmed:
        assert {"passed", "next_return", "checks", "conditional_hit"} <= set(row["realized"])
    summary = summarize_confirm_rows(
        [
            {
                "strategy_id": strategy_id,
                "strategy_name": config.name,
                "stats": row["stats"],
                "realized": row["realized"],
            }
            for row in conn.confirms.values()
        ]
    )
    passed = [row["realized"] for row in confirmed if row["realized"]["passed"]]
    hits = [row for row in passed if row["conditional_hit"]]
    assert summary["candidates"] == 30
    assert summary["backfilled"] == 29
    assert summary["passed"] == len(passed)
    assert summary["condition_hit_rate"] == pytest.approx(len(hits) / len(passed) if passed else 0)


# ---- 存储与 API ----


def test_save_confirm_rows_uses_upsert() -> None:
    calls: list[tuple[str, Any]] = []

    class Cursor:
        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *_: Any) -> bool:
            return False

        def execute(self, sql: str, params: Any) -> None:
            calls.append((sql, params))

    class Conn:
        def cursor(self) -> Cursor:
            return Cursor()

    signal = Signal(
        trade_date=date(2026, 10, 30),
        symbol="600000.SH",
        rank=1,
        score=1.0,
        weight=1.0,
        factor_contributions={},
        reason_codes=["涨停"],
    )
    condition, stats = derive_conditions(_planted_history(), ConfirmRules(min_history_samples=20))
    rows = generate_confirm_rows(11, date(2026, 10, 30), [signal], condition, stats)
    assert save_confirm_rows(Conn(), rows) == 1  # type: ignore[arg-type]
    sql, params = calls[-1]
    assert "ON CONFLICT" in sql
    assert params[2] == "600000.SH"
    assert json.loads(params[3]) == ["涨停"]
    assert json.loads(params[4])["open_gap_range"] == list(condition.open_gap_range)


class _FakeRepository:
    def __init__(self) -> None:
        self.calls: list[tuple[date, int | None]] = []

    def confirm(self, trade_date: date, strategy_id: int | None = None) -> dict[str, Any]:
        self.calls.append((trade_date, strategy_id))
        return {
            "trade_date": trade_date.isoformat(),
            "strategy_id": strategy_id,
            "items": [
                {
                    "trade_date": trade_date.isoformat(),
                    "strategy_id": 11,
                    "strategy_name": "涨停洗盘",
                    "symbol": "600000.SH",
                    "candidate_reason": ["涨停"],
                    "conditions": {
                        "open_gap_range": [0.0, 0.03],
                        "money_rate_min": 1.2,
                        "intraday_confirm": True,
                    },
                    "stats": {
                        "sample_n": 42,
                        "hit_rate": 0.62,
                        "base_hit_rate": 0.48,
                    },
                    "realized": None,
                }
            ],
            "summary": {
                "candidates": 1,
                "backfilled": 0,
                "passed": 0,
                "hits": 0,
                "condition_hit_rate": None,
            },
        }


def test_confirm_api_returns_conditions_and_history_hit_rate() -> None:
    repo = _FakeRepository()
    client = TestClient(create_app(repo=repo, static_dir=Path("/nonexistent")))

    response = client.get("/api/confirm/2026-10-30", params={"strategy_id": 11})
    assert response.status_code == 200
    payload = response.json()
    assert repo.calls == [(date(2026, 10, 30), 11)]
    assert payload["items"][0]["conditions"]["open_gap_range"] == [0.0, 0.03]
    assert payload["items"][0]["stats"]["hit_rate"] == 0.62
    assert payload["summary"]["candidates"] == 1

    invalid = client.get("/api/confirm/2026-10-30", params={"strategy_id": 0})
    assert invalid.status_code == 422


def test_confirm_payload_summarizes_realized_rows() -> None:
    class Cursor:
        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *_: Any) -> bool:
            return False

        def execute(self, sql: str, params: Any) -> None:
            assert "next_day_confirm" in sql

        def fetchall(self) -> list[tuple[Any, ...]]:
            return [
                (
                    date(2026, 10, 30),
                    11,
                    "涨停洗盘",
                    "600000.SH",
                    ["涨停"],
                    {"open_gap_range": [0.0, 0.03], "money_rate_min": 1.2},
                    {"sample_n": 40, "hit_rate": 0.6},
                    {"passed": True, "hit": True, "conditional_hit": True},
                ),
                (
                    date(2026, 10, 30),
                    11,
                    "涨停洗盘",
                    "000001.SZ",
                    ["涨停"],
                    {"open_gap_range": [0.0, 0.03], "money_rate_min": 1.2},
                    {"sample_n": 40, "hit_rate": 0.6},
                    None,
                ),
            ]

    class Conn:
        def cursor(self) -> Cursor:
            return Cursor()

    payload = confirm_payload(Conn(), date(2026, 10, 30), 11)  # type: ignore[arg-type]
    assert payload["summary"]["candidates"] == 2
    assert payload["summary"]["backfilled"] == 1
    assert payload["summary"]["condition_hit_rate"] == 1.0
    assert payload["summary"]["by_strategy"][0]["strategy_name"] == "涨停洗盘"
    assert payload["items"][1]["realized"] is None
