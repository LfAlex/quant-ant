"""票 31 测试：因子 bootstrap + 流水线未注册告警 + 注册表端点。"""

from __future__ import annotations

import importlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pandas as pd
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.factor.bootstrap import (
    bootstrap_factors,
    discover_factor_specs,
    plan_bootstrap,
)
from quant.factor.engine import FactorData, LocalFactorEngine
from quant.factor.registry import FactorSpec
from quant.factor.storage import factor_path, load_factor_values, store_factor_values
from quant.pipeline import backend as backend_module
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineContext


class _FakeCursor:
    def __init__(self, conn: _FakeRegistryConn) -> None:
        self.conn = conn
        self._one: tuple[Any, ...] | None = None
        self._many: list[tuple[Any, ...]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        query = " ".join(sql.split())
        params = params or ()
        self._one = None
        self._many = []

        if query.startswith("SELECT factor_id, params, preprocess, func_name, version, category"):
            row = self.conn.rows.get(params[0])
            if row is not None:
                self._one = (
                    row["factor_id"],
                    row["params"],
                    row["preprocess"],
                    row["func_name"],
                    row["version"],
                    row["category"],
                    row["display_name"],
                    row["description"],
                    row["metadata"],
                )
        elif query.startswith(
            "SELECT factor_id, name, category, func_name, params, preprocess, version, status"
        ):
            row = self.conn.rows.get(params[0])
            if row is not None:
                self._one = (
                    row["factor_id"],
                    row["name"],
                    row["category"],
                    row["func_name"],
                    row["params"],
                    row["preprocess"],
                    row["version"],
                    row["status"],
                    row["display_name"],
                    row["description"],
                    row["metadata"],
                )
        elif query.startswith(
            "SELECT name, category, func_name, params, preprocess, version, status"
        ):
            rows = sorted(self.conn.rows.values(), key=lambda item: item["name"])
            if "WHERE category" in query:
                rows = [item for item in rows if item["category"] == params[0]]
            self._many = [
                (
                    row["name"],
                    row["category"],
                    row["func_name"],
                    row["params"],
                    row["preprocess"],
                    row["version"],
                    row["status"],
                    row["display_name"],
                    row["description"],
                    row["metadata"],
                )
                for row in rows
            ]
        elif "metadata->>'coverage_class'" in query:
            rows = sorted(self.conn.rows.values(), key=lambda item: item["name"])
            self._many = [
                (row["name"],)
                for row in rows
                if json.loads(row["metadata"]).get("coverage_class") == params[0]
            ]
        elif query.startswith("INSERT INTO factor_registry"):
            (
                name,
                category,
                func_name,
                display_name,
                description,
                params_json,
                preprocess,
                version,
                status,
                metadata,
            ) = params
            factor_id = self.conn.next_id
            self.conn.next_id += 1
            self.conn.rows[name] = {
                "factor_id": factor_id,
                "name": name,
                "category": category,
                "func_name": func_name,
                "display_name": display_name,
                "description": description,
                "params": params_json,
                "preprocess": preprocess,
                "version": version,
                "status": status,
                "metadata": metadata,
            }
            self._one = (factor_id,)
        elif query.startswith("UPDATE factor_registry SET params"):
            (
                params_json,
                preprocess_json,
                func_name,
                version,
                category,
                display_name,
                description,
                metadata,
                factor_id,
            ) = params
            row = next(item for item in self.conn.rows.values() if item["factor_id"] == factor_id)
            row.update(
                {
                    "params": params_json,
                    "preprocess": preprocess_json,
                    "func_name": func_name,
                    "version": version,
                    "category": category,
                    "display_name": display_name,
                    "description": description,
                    "metadata": metadata,
                }
            )
            self._one = (factor_id,)
        else:
            raise AssertionError(f"未预期的 SQL：{sql}")

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._one

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._many


class _FakeRegistryConn:
    """模拟 factor_registry 的内存连接（jsonb 以字符串存储）。"""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.next_id = 1

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:  # pragma: no cover - 兼容脚本调用
        pass


def _seed(
    conn: _FakeRegistryConn,
    spec: FactorSpec,
    *,
    status: str | None = None,
    version: int = 1,
) -> None:
    factor_id = conn.next_id
    conn.next_id += 1
    conn.rows[spec.name] = {
        "factor_id": factor_id,
        "name": spec.name,
        "category": spec.category,
        "func_name": spec.func_name,
        "display_name": spec.display_name,
        "description": spec.description,
        "params": json.dumps(spec.params),
        "preprocess": json.dumps(spec.preprocess),
        "version": version,
        "status": status or spec.status,
        "metadata": json.dumps(spec.metadata),
    }


def _price_panel(days: int = 30) -> pd.DataFrame:
    dates = pd.date_range("2026-09-01", periods=days, freq="B")
    return pd.DataFrame(
        {
            "600519.SH": [100 + i * 0.5 for i in range(days)],
            "000001.SZ": [10 + (i % 3) * 0.2 for i in range(days)],
        },
        index=dates,
    )


def test_discover_factory_factors_all_importable():
    specs = discover_factor_specs()

    assert len(specs) == 89
    names = {spec.name for spec in specs}
    assert {
        "momentum_20",
        "ma_cross",
        "rsi_14",
        "turnover_5d",
        "volume_ratio_5",
        "pe_ttm",
        "pb",
        "roe_ttm",
        "profit_yoy",
        "margin_change_5d",
        "lhb_net",
        "limit_up_status",
        "main_net_flow_5d",
        "chan_third_buy",
        "chan_bi_direction",
        "chan_zhongshu_position",
        "ma_spread_5_10_20",
        "ma_bull_alignment",
        "bias_20",
        "above_ma250",
        "ma250_rising",
        "atr_pct_14",
        "boll_bw_20",
        "donchian_breakout_20",
        "donchian_breakdown_10",
        "kv_prev5",
        "vwap_dev_pct",
        "rps_20",
        "swing_high",
        "swing_low",
        "box_state",
        "gap_up",
        "n_pattern",
        "weekly_hist_pos",
        "weekly_ma30_above",
        "ema13_dev_pct",
        "day_rsi_below_50",
        "macd_bottom_divergence",
        "macd_top_divergence",
        "price_low_volume_shrink",
        "emotion_score",
        "limit_premium_y1",
        "limit_premium_y2",
        "first_board_success",
        "s19_pullback_signal",
        "s21_retest_confirm",
        "s24_yearline_break",
        "s25_shrink_pullback",
        "s28_ma_expansion",
        "s20_box_breakout",
        "s34_box_reversion",
        "s38_turtle_20_10",
        "s26_oversold_rebound",
        "s27_gap_reclaim",
        "s30_triple_screen",
        "s33_divergence",
        "s10_second_wave",
        "s15_n_pattern",
        "s35_dow_confirm",
        "s37_chip_concentration",
    } <= names

    for spec in specs:
        module_path, _, func_attr = spec.func_name.rpartition(".")
        module = importlib.import_module(module_path)
        assert callable(getattr(module, func_attr))
        assert spec.category in {"tech", "fundamental", "fund", "capital", "alt"}
        assert spec.display_name.strip()
        assert spec.description.strip()
        for section in ("定义", "计算", "数据", "判断意义"):
            assert section in spec.description


def test_plan_bootstrap_classification():
    specs = discover_factor_specs()
    momentum = next(spec for spec in specs if spec.name == "momentum_20")

    changed = FactorSpec(
        name=momentum.name,
        category=momentum.category,
        func_name=momentum.func_name,
        display_name=momentum.display_name,
        description=momentum.description,
        params={"window": momentum.params.get("window", 20) + 10},
        preprocess=momentum.preprocess,
    )

    to_register, to_update, skipped = plan_bootstrap([momentum], [momentum, changed])

    assert not to_register
    assert [spec.name for spec in to_update] == ["momentum_20"]
    assert skipped == ["momentum_20"]

    lifecycle_owned = replace(momentum, status="retired")
    assert plan_bootstrap([lifecycle_owned], [momentum])[2] == ["momentum_20"]


def test_bootstrap_registers_all_and_is_idempotent():
    conn = _FakeRegistryConn()

    first = bootstrap_factors(conn)

    assert first.discovered == len(discover_factor_specs())
    assert len(first.registered) == first.discovered
    assert first.updated == []
    assert all(row["status"] == "active" for row in conn.rows.values())

    versions = {name: row["version"] for name, row in conn.rows.items()}
    second = bootstrap_factors(conn)

    assert second.registered == []
    assert second.updated == []
    assert second.skipped == sorted(versions)
    assert {name: row["version"] for name, row in conn.rows.items()} == versions


def test_bootstrap_preserves_lifecycle_status():
    """自动降权写入的 review/retired 不能被 bootstrap 覆写回 active。"""
    conn = _FakeRegistryConn()
    momentum = next(spec for spec in discover_factor_specs() if spec.name == "momentum_20")
    _seed(conn, momentum, status="retired", version=3)

    report = bootstrap_factors(conn, [momentum])

    assert report.updated == []
    assert report.skipped == ["momentum_20"]
    assert conn.rows["momentum_20"]["status"] == "retired"
    assert conn.rows["momentum_20"]["version"] == 3


def test_bootstrap_updates_metadata_without_touching_status():
    conn = _FakeRegistryConn()
    momentum = next(spec for spec in discover_factor_specs() if spec.name == "momentum_20")
    _seed(conn, momentum, status="review", version=2)
    conn.rows["momentum_20"]["metadata"] = json.dumps({"coverage_class": "structural"})

    report = bootstrap_factors(conn, [momentum])

    assert report.updated == [
        {"name": "momentum_20", "factor_id": conn.rows["momentum_20"]["factor_id"]}
    ]
    assert conn.rows["momentum_20"]["status"] == "review"
    assert conn.rows["momentum_20"]["version"] == 2
    assert json.loads(conn.rows["momentum_20"]["metadata"]) == momentum.metadata


def test_bootstrap_backfills_display_metadata_without_changing_lifecycle():
    conn = _FakeRegistryConn()
    momentum = next(spec for spec in discover_factor_specs() if spec.name == "momentum_20")
    _seed(conn, momentum, status="review", version=4)
    row = conn.rows["momentum_20"]
    row["display_name"] = ""
    row["description"] = ""
    row["source_type"] = "system"

    first = bootstrap_factors(conn, [momentum])

    assert first.updated == [{"name": "momentum_20", "factor_id": row["factor_id"]}]
    assert row["display_name"] == momentum.display_name
    assert row["description"] == momentum.description
    assert row["version"] == 4
    assert row["status"] == "review"
    assert row["source_type"] == "system"

    second = bootstrap_factors(conn, [momentum])
    assert second.registered == []
    assert second.updated == []
    assert second.skipped == ["momentum_20"]


def test_bootstrap_compute_store_read_roundtrip(tmp_path: Path):
    conn = _FakeRegistryConn()
    bootstrap_factors(conn, discover_factor_specs())
    engine = LocalFactorEngine(conn)
    close = _price_panel()
    data = FactorData(hfq_close=close)

    values = engine.compute_with_preprocess("momentum_20", data)

    assert not values.empty
    assert values.iloc[-1].notna().all()

    written = store_factor_values(tmp_path, "momentum_20", values)
    loaded = load_factor_values(tmp_path, "momentum_20")

    expected = values.dropna(how="all")
    assert written == values.notna().sum().sum()
    assert loaded.shape == expected.shape
    assert loaded.iloc[-1].notna().all()


def test_pipeline_warns_and_reports_unregistered(tmp_path: Path):
    conn = _FakeRegistryConn()
    bootstrap_factors(conn, discover_factor_specs())
    backend = DefaultBackend(conn, tmp_path)
    backend._active_configs = lambda trade_date: [  # type: ignore[method-assign]
        SimpleNamespace(config=SimpleNamespace(factor_names=["momentum_20", "ghost_factor"]))
    ]
    close = _price_panel()
    backend._build_factor_data = (  # type: ignore[method-assign]
        lambda symbols, start, end, **kwargs: FactorData(hfq_close=close)
    )
    last = close.index[-1].date()
    ctx = PipelineContext(
        trade_date=last,
        data_snapshot_date=last,
        symbols=list(close.columns),
        recompute_dates=[last],
    )

    warned: list[str] = []
    with patch.object(
        backend_module.logger,
        "warning",
        side_effect=lambda message, *args: warned.append(str(message).format(*args)),
    ):
        detail = backend.factors(ctx)

    assert detail["factors"] >= 1
    assert "ghost_factor" in detail["skipped_names"]
    assert "momentum_20" not in detail["skipped_names"]
    assert any("ghost_factor" in message for message in warned)
    assert factor_path(tmp_path, "momentum_20", last).exists()


def test_registry_endpoint_exposes_active_counts():
    row = {
        "factor_id": 1,
        "name": "momentum_20",
        "display_name": "20日动量",
        "description": "定义：20 日动量。计算：20 日收益。数据：后复权收盘价。判断意义：识别趋势。",
        "category": "tech",
        "func_name": "quant.factor.factors.momentum.momentum_20",
        "version": 2,
        "status": "active",
        "params": {"window": 20},
        "preprocess": ["winsorize"],
    }

    class _Repo:
        def factor_registry(self, category: str | None = None) -> dict[str, Any]:
            return {"total": 1, "active": 1, "factors": [dict(row)]}

    app = create_app(repo=_Repo(), static_dir=Path("/nonexistent"))
    client = TestClient(app)

    response = client.get("/api/factors/registry")

    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert payload["active"] == 1
    assert payload["factors"][0]["func_name"].endswith("momentum_20")
