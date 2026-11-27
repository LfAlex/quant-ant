"""票 10 测试：FactorEngine 抽象 + 函数式注册。"""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pandas as pd

from quant.factor.engine import (
    FactorData,
    FactorEngine,
    LocalFactorEngine,
    register_factor_decorator,
)
from quant.factor.preprocess import (
    apply_preprocess,
    winsorize,
    zscore,
)
from quant.factor.registry import (
    FactorSpec,
    get_factor_spec,
    list_factors,
    register_factor,
    retire_factor,
)


def _mock_conn_with_cursor():
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


def test_register_factor_writes_to_pg():
    """注册因子写入 PG 注册表。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchone.side_effect = [None, (1,)]

    spec = FactorSpec(
        name="momentum_20",
        category="tech",
        func_name="quant.factor.factors.momentum.momentum_20",
        display_name="20日动量",
        description=("定义：20 日动量。计算：20 日收益。数据：前复权收盘价。判断意义：识别趋势。"),
        params={"window": 20},
        preprocess=["winsorize", "zscore", "neutralize_industry"],
    )

    factor_id = register_factor(conn, spec)
    assert factor_id == 1
    cursor.execute.assert_called()


def test_register_same_spec_returns_existing_id():
    """相同规格注册返回已有 id，不重复创建。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchone.return_value = (
        1,
        {"window": 20},
        ["winsorize", "zscore"],
        "quant.factor.factors.momentum.momentum_20",
        1,
        "tech",
        "20日动量",
        "定义：20 日动量。计算：20 日收益。数据：前复权收盘价。判断意义：识别趋势。",
        {},
    )

    spec = FactorSpec(
        name="momentum_20",
        category="tech",
        func_name="quant.factor.factors.momentum.momentum_20",
        display_name="20日动量",
        description=("定义：20 日动量。计算：20 日收益。数据：前复权收盘价。判断意义：识别趋势。"),
        params={"window": 20},
        preprocess=["winsorize", "zscore"],
    )

    factor_id = register_factor(conn, spec)
    assert factor_id == 1


def test_version_auto_increment_on_change():
    """因子定义变化时版本自增。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchone.side_effect = [
        (
            1,
            {"window": 20},
            ["winsorize"],
            "quant.factor.factors.momentum.momentum_20",
            1,
            "tech",
            "20日动量",
            "定义：20 日动量。计算：20 日收益。数据：前复权收盘价。判断意义：识别趋势。",
            {},
        ),
        (2,),
    ]

    spec = FactorSpec(
        name="momentum_20",
        category="tech",
        func_name="quant.factor.factors.momentum.momentum_20",
        display_name="20日动量",
        description=("定义：20 日动量。计算：20 日收益。数据：前复权收盘价。判断意义：识别趋势。"),
        params={"window": 30},
        preprocess=["winsorize", "zscore"],
    )

    factor_id = register_factor(conn, spec)
    assert factor_id == 2

    update_sql = " ".join(cursor.execute.call_args_list[-1].args[0].split())
    assert "status" not in update_sql


def test_display_metadata_change_does_not_increment_version():
    conn, cursor = _mock_conn_with_cursor()
    cursor.fetchone.side_effect = [
        (
            1,
            {"window": 20},
            ["zscore"],
            "quant.factor.factors.momentum.momentum_20",
            3,
            "tech",
            "旧中文名",
            "旧说明",
            {},
        ),
        (1,),
    ]
    spec = FactorSpec(
        name="momentum_20",
        category="tech",
        func_name="quant.factor.factors.momentum.momentum_20",
        display_name="20日动量",
        description="定义、计算、数据和判断意义完整的新说明。",
        params={"window": 20},
        preprocess=["zscore"],
    )

    assert register_factor(conn, spec) == 1
    update_params = cursor.execute.call_args_list[-1].args[1]
    assert update_params[3] == 3
    assert update_params[5:7] == ("20日动量", "定义、计算、数据和判断意义完整的新说明。")


def test_compute_outputs_date_x_symbol():
    """compute 输出 date × symbol 截面表，NaN 不填充。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchone.return_value = (
        1,
        "momentum_20",
        "tech",
        "quant.factor.factors.momentum.momentum_20",
        {"window": 2},
        ["winsorize", "zscore"],
        1,
        "active",
        "20日动量",
        "20 日动量详细说明。",
        {},
    )

    engine = LocalFactorEngine(conn)

    dates = pd.date_range("2024-01-01", periods=5, freq="B")
    symbols = ["600519.SH", "000001.SZ"]
    close_data = pd.DataFrame(
        [[100, 50], [102, 51], [101, 49], [103, 52], [105, 53]],
        index=dates,
        columns=pd.Index(symbols),
    )

    data = FactorData(qfq_close=close_data)
    result = engine.compute("momentum_20", data)

    assert isinstance(result, pd.DataFrame)
    assert result.shape == (5, 2)
    assert result.iloc[0].isna().all()
    assert result.iloc[1].isna().all()
    assert not result.iloc[2:].isna().all().all()


def test_deterministic_compute():
    """同一输入两次计算结果一致。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchone.return_value = (
        1,
        "momentum_20",
        "tech",
        "quant.factor.factors.momentum.momentum_20",
        {"window": 2},
        [],
        1,
        "active",
        "20日动量",
        "20 日动量详细说明。",
        {},
    )

    engine = LocalFactorEngine(conn)

    dates = pd.date_range("2024-01-01", periods=5, freq="B")
    symbols = ["600519.SH", "000001.SZ"]
    close_data = pd.DataFrame(
        [[100, 50], [102, 51], [101, 49], [103, 52], [105, 53]],
        index=dates,
        columns=pd.Index(symbols),
    )

    data = FactorData(qfq_close=close_data)
    result1 = engine.compute("momentum_20", data)
    result2 = engine.compute("momentum_20", data)

    pd.testing.assert_frame_equal(result1, result2)


def test_protocol_swap():
    """协议测试：换一个同接口的引擎实现，注册与计算行为不变。"""

    class MockFactorEngine:
        def __init__(self):
            self._specs: dict[str, FactorSpec] = {}
            self._next_id = 1

        def register(self, spec: FactorSpec) -> int:
            self._specs[spec.name] = spec
            fid = self._next_id
            self._next_id += 1
            return fid

        def compute(self, factor_name: str, data: FactorData) -> pd.DataFrame:
            spec = self._specs.get(factor_name)
            if spec is None:
                raise ValueError(f"因子 {factor_name!r} 未注册")
            close = data.qfq_close
            window = spec.params.get("window", 20)
            return close.pct_change(window)  # type: ignore[return-value]

        def compute_with_preprocess(
            self,
            factor_name: str,
            data: FactorData,
        ) -> pd.DataFrame:
            return self.compute(factor_name, data)

    mock_engine = MockFactorEngine()

    assert isinstance(mock_engine, FactorEngine)

    spec = FactorSpec(
        name="test_momentum",
        category="tech",
        func_name="test.func",
        display_name="测试动量",
        description="定义：测试动量。计算：窗口收益。数据：测试行情。判断意义：验证协议。",
        params={"window": 5},
    )
    fid = mock_engine.register(spec)
    assert fid == 1

    dates = pd.date_range("2024-01-01", periods=10, freq="B")
    close = pd.DataFrame(
        np.random.randn(10, 3).cumsum(axis=0) + 100,
        index=dates,
        columns=pd.Index(["A", "B", "C"]),
    )
    data = FactorData(qfq_close=close)
    result = mock_engine.compute("test_momentum", data)
    assert result.shape == (10, 3)


def test_winsorize():
    """去极值：极端值被截断（截面内）。"""
    df = pd.DataFrame([[1.0, 2.0, 3.0, 100.0, 2.5, 3.5, 2.8]], columns=list("ABCDEFG"))
    result = winsorize(df, n_std=3.0)
    assert result.iloc[0].max() < 100.0
    assert result.iloc[0].min() > 0.5


def test_zscore():
    """标准化：截面均值 ≈ 0，标准差 ≈ 1。"""
    df = pd.DataFrame([list(range(1, 11))], columns=list("ABCDEFGHIJ"))
    result = zscore(df)
    assert abs(result.iloc[0].mean()) < 1e-10
    assert abs(result.iloc[0].std() - 1.0) < 1e-10


def test_apply_preprocess_pipeline():
    """预处理流水线按顺序执行。"""
    df = pd.DataFrame([[1.0, 2.0, 3.0, 4.0, 5.0]], columns=list("ABCDE"))
    result = apply_preprocess(df, ["winsorize", "zscore"])
    assert abs(result.iloc[0].mean()) < 1e-10


def test_register_factor_decorator():
    """装饰器附加 _factor_spec 属性。"""

    @register_factor_decorator(
        name="test_factor",
        category="tech",
        display_name="  测试因子  ",
        description="  定义、计算、数据和判断意义完整的测试说明。  ",
        params={"window": 10},
        preprocess=["zscore"],
    )
    def test_factor(data: FactorData, params: dict) -> pd.DataFrame:
        return pd.DataFrame()

    assert hasattr(test_factor, "_factor_spec")
    spec = test_factor._factor_spec
    assert spec.name == "test_factor"
    assert spec.category == "tech"
    assert spec.display_name == "测试因子"
    assert spec.description == "定义、计算、数据和判断意义完整的测试说明。"
    assert spec.params == {"window": 10}
    assert spec.preprocess == ["zscore"]


def test_get_factor_spec():
    """按 factor_id 查询因子规格。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchone.return_value = (
        "momentum_20",
        "tech",
        "quant.factor.factors.momentum.momentum_20",
        {"window": 20},
        ["winsorize", "zscore"],
        1,
        "active",
        "20日动量",
        "20 日动量详细说明。",
        {},
    )

    spec = get_factor_spec(conn, 1)
    assert spec is not None
    assert spec.name == "momentum_20"
    assert spec.params == {"window": 20}


def test_list_factors():
    """列出所有注册因子。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchall.return_value = [
        (
            "momentum_20",
            "tech",
            "func1",
            {"window": 20},
            ["zscore"],
            1,
            "active",
            "20日动量",
            "20 日动量详细说明。",
            {},
        ),
        (
            "rsi_14",
            "tech",
            "func2",
            {"window": 14},
            [],
            1,
            "active",
            "14日相对强弱",
            "RSI 详细说明。",
            {},
        ),
    ]

    specs = list_factors(conn)
    assert len(specs) == 2
    assert specs[0].name == "momentum_20"
    assert specs[1].name == "rsi_14"


def test_retire_factor():
    """退役因子。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.rowcount = 1
    result = retire_factor(conn, "momentum_20")
    assert result is True
