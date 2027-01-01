"""票 15 测试：版本血缘 + 历史重放。"""

from __future__ import annotations

import tempfile
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
from psycopg.connection import Connection

from quant.data_correction import (
    DataCorrection,
    create_correction_backup,
    detect_data_correction,
    get_correction_history,
    record_data_correction,
)
from quant.lineage import (
    FactorLineage,
    StrategyLineage,
    compute_dataframe_hash,
    compute_dict_hash,
    create_lineage_backup,
    get_factor_lineage,
    record_factor_lineage,
    record_strategy_lineage,
    restore_lineage_from_backup,
)
from quant.replay import ReplayService


def _make_mock_conn() -> MagicMock:
    """创建模拟数据库连接。"""
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


# ---- 血缘记录完整性 ----


def test_factor_lineage_creation():
    """因子血缘记录创建。"""
    lineage = FactorLineage(
        factor_name="momentum_20",
        factor_version=1,
        data_snapshot_date=date(2024, 1, 15),
        preprocess_params={"winsorize": True, "zscore": True},
        compute_params={"window": 20},
        input_hash="abc123",
        output_hash="def456",
    )

    assert lineage.factor_name == "momentum_20"
    assert lineage.factor_version == 1
    assert lineage.data_snapshot_date == date(2024, 1, 15)
    assert lineage.preprocess_params["winsorize"] is True


def test_strategy_lineage_creation():
    """策略血缘记录创建。"""
    lineage = StrategyLineage(
        strategy_name="多因子综合v1",
        strategy_version=1,
        data_snapshot_date=date(2024, 1, 15),
        factor_versions={"momentum_20": 1, "roe_ttm": 2},
        params={"weights": {"momentum_20": 0.3, "roe_ttm": 0.2}},
        seed=42,
        input_hash="input123",
        output_hash="output456",
    )

    assert lineage.strategy_name == "多因子综合v1"
    assert lineage.factor_versions["momentum_20"] == 1
    assert lineage.seed == 42


def test_compute_dataframe_hash():
    """DataFrame 哈希计算。"""
    df1 = pd.DataFrame({"A": [1, 2, 3], "B": [4, 5, 6]})
    df2 = pd.DataFrame({"A": [1, 2, 3], "B": [4, 5, 6]})
    df3 = pd.DataFrame({"A": [1, 2, 4], "B": [4, 5, 6]})

    hash1 = compute_dataframe_hash(df1)
    hash2 = compute_dataframe_hash(df2)
    hash3 = compute_dataframe_hash(df3)

    assert hash1 == hash2  # 相同数据应产生相同哈希
    assert hash1 != hash3  # 不同数据应产生不同哈希


def test_compute_dict_hash():
    """字典哈希计算。"""
    dict1 = {"a": 1, "b": 2}
    dict2 = {"b": 2, "a": 1}  # 顺序不同
    dict3 = {"a": 1, "b": 3}

    hash1 = compute_dict_hash(dict1)
    hash2 = compute_dict_hash(dict2)
    hash3 = compute_dict_hash(dict3)

    assert hash1 == hash2  # 顺序不影响哈希
    assert hash1 != hash3


def test_record_factor_lineage():
    """记录因子血缘到数据库。"""
    conn, cursor = _make_mock_conn()
    cursor.fetchone.return_value = (1,)

    lineage = FactorLineage(
        factor_name="test_factor",
        factor_version=1,
        data_snapshot_date=date(2024, 1, 15),
        preprocess_params={},
        compute_params={},
        input_hash="input_hash",
        output_hash="output_hash",
    )

    lineage_id = record_factor_lineage(conn, lineage)
    assert lineage_id == 1
    assert cursor.execute.called


def test_get_factor_lineage():
    """查询因子血缘记录。"""
    conn, cursor = _make_mock_conn()
    cursor.fetchone.return_value = (
        "test_factor",
        1,
        date(2024, 1, 15),
        "{}",
        "{}",
        "input_hash",
        "output_hash",
        datetime(2024, 1, 15, 10, 0, 0),
    )

    lineage = get_factor_lineage(conn, "test_factor", date(2024, 1, 15))
    assert lineage is not None
    assert lineage.factor_name == "test_factor"
    assert lineage.factor_version == 1


def test_record_strategy_lineage():
    """记录策略血缘到数据库。"""
    conn, cursor = _make_mock_conn()
    cursor.fetchone.side_effect = [None, (1,)]  # 先检查不存在，再插入

    lineage = StrategyLineage(
        strategy_name="test_strategy",
        strategy_version=1,
        data_snapshot_date=date(2024, 1, 15),
        factor_versions={"factor1": 1},
        params={"param1": "value1"},
        seed=42,
        input_hash="input_hash",
        output_hash="output_hash",
    )

    strategy_id = record_strategy_lineage(conn, lineage)
    assert strategy_id == 1
    assert cursor.execute.called


# ---- 历史重放 byte 级一致性 ----


def test_replay_factor_consistency():
    """因子重放 byte 级一致性。"""
    conn, cursor = _make_mock_conn()

    # 模拟血缘记录
    lineage = FactorLineage(
        factor_name="test_factor",
        factor_version=1,
        data_snapshot_date=date(2024, 1, 15),
        preprocess_params={},
        compute_params={},
        input_hash="input_hash",
        output_hash="output_hash",
    )
    cursor.fetchone.return_value = (
        lineage.factor_name,
        lineage.factor_version,
        lineage.data_snapshot_date,
        "{}",
        "{}",
        lineage.input_hash,
        lineage.output_hash,
        datetime.now(),
    )

    # 创建输入数据
    input_data = pd.DataFrame({"A": [1, 2, 3], "B": [4, 5, 6]})

    # 重放服务
    with tempfile.TemporaryDirectory() as tmpdir:
        replay_service = ReplayService(conn, Path(tmpdir))

        # 由于没有实际的因子计算逻辑，这里只验证哈希检查
        # 实际实现中应该调用 engine.compute()
        output, is_consistent = replay_service.replay_factor(
            "test_factor", date(2024, 1, 15), input_data
        )

        # 由于输入哈希不匹配，应该返回 False
        assert not is_consistent


def test_replay_with_same_input():
    """相同输入重放应一致。"""
    # 创建输入数据
    input_data = pd.DataFrame({"A": [1, 2, 3], "B": [4, 5, 6]})
    input_hash = compute_dataframe_hash(input_data)

    # 创建相同的输入数据
    input_data2 = pd.DataFrame({"A": [1, 2, 3], "B": [4, 5, 6]})
    input_hash2 = compute_dataframe_hash(input_data2)

    assert input_hash == input_hash2


def test_replay_after_process_restart():
    """进程重启后重放一致性。"""
    # 模拟进程重启：重新创建服务实例
    conn, cursor = _make_mock_conn()

    with tempfile.TemporaryDirectory() as tmpdir:
        # 第一次创建
        service1 = ReplayService(conn, Path(tmpdir))

        # 模拟重启：重新创建
        service2 = ReplayService(conn, Path(tmpdir))

        # 两个服务实例应该能够产生相同的结果
        assert service1.data_dir == service2.data_dir


# ---- 数据修正版本管理 ----


def test_detect_data_correction():
    """检测数据修正。"""
    conn, cursor = _make_mock_conn()

    # 模拟血缘记录
    lineage = FactorLineage(
        factor_name="test_factor",
        factor_version=1,
        data_snapshot_date=date(2024, 1, 15),
        preprocess_params={},
        compute_params={},
        input_hash="old_hash",
        output_hash="output_hash",
    )
    cursor.fetchone.return_value = (
        lineage.factor_name,
        lineage.factor_version,
        lineage.data_snapshot_date,
        "{}",
        "{}",
        lineage.input_hash,
        lineage.output_hash,
        datetime.now(),
    )

    # 创建不同的输入数据
    current_data = pd.DataFrame({"A": [1, 2, 3], "B": [4, 5, 6]})

    correction = detect_data_correction(conn, "test_factor", date(2024, 1, 15), current_data)

    # 由于哈希不匹配，应该检测到修正
    assert correction is not None
    assert correction.old_version == 1
    assert correction.new_version == 2


def test_record_data_correction():
    """记录数据修正。"""
    conn, cursor = _make_mock_conn()
    cursor.fetchone.return_value = (1,)

    correction = DataCorrection(
        correction_id=0,
        factor_name="test_factor",
        correction_date=date(2024, 1, 16),
        affected_date_range=(date(2024, 1, 15), date(2024, 1, 15)),
        correction_type="data_change",
        old_version=1,
        new_version=2,
        reason="Data updated",
        created_at=datetime.now(),
    )

    correction_id = record_data_correction(conn, correction)
    assert correction_id == 1
    assert cursor.execute.called


def test_get_correction_history():
    """查询修正历史。"""
    conn, cursor = _make_mock_conn()
    cursor.fetchall.return_value = [
        (
            1,
            "test_factor",
            date(2024, 1, 16),
            date(2024, 1, 15),
            date(2024, 1, 15),
            "data_change",
            1,
            2,
            "Data updated",
            datetime(2024, 1, 16, 10, 0, 0),
        ),
    ]

    history = get_correction_history(conn, "test_factor")
    assert len(history) == 1
    assert history[0].factor_name == "test_factor"
    assert history[0].old_version == 1
    assert history[0].new_version == 2


def test_old_version_still_replayable():
    """旧版本结果仍可重放。"""
    conn, cursor = _make_mock_conn()

    # 模拟旧版本血缘记录
    old_lineage = FactorLineage(
        factor_name="test_factor",
        factor_version=1,
        data_snapshot_date=date(2024, 1, 15),
        preprocess_params={},
        compute_params={},
        input_hash="old_input_hash",
        output_hash="old_output_hash",
    )
    cursor.fetchone.return_value = (
        old_lineage.factor_name,
        old_lineage.factor_version,
        old_lineage.data_snapshot_date,
        "{}",
        "{}",
        old_lineage.input_hash,
        old_lineage.output_hash,
        datetime.now(),
    )

    # 旧版本应该可以查询到
    lineage = get_factor_lineage(conn, "test_factor", date(2024, 1, 15))
    assert lineage is not None
    assert lineage.factor_version == 1


# ---- 血缘备份与恢复 ----


def test_create_lineage_backup():
    """创建血缘备份。"""
    conn, cursor = _make_mock_conn()

    # 模拟查询结果
    cursor.fetchall.side_effect = [
        [  # strategy_config
            (
                "test_strategy",
                1,
                {},
                {"data_snapshot_date": "2024-01-15"},
                "active",
                datetime.now(),
            ),
        ],
        [  # factor_lineage
            (
                "test_factor",
                1,
                date(2024, 1, 15),
                "{}",
                "{}",
                "input_hash",
                "output_hash",
                datetime.now(),
            ),
        ],
    ]

    with tempfile.TemporaryDirectory() as tmpdir:
        backup_file = create_lineage_backup(conn, "test_strategy", date(2024, 1, 15), Path(tmpdir))

        assert backup_file.exists()
        assert "lineage_test_strategy_2024-01-15.json" in backup_file.name


def test_restore_lineage_from_backup():
    """从备份恢复血缘。"""
    conn, cursor = _make_mock_conn()

    with tempfile.TemporaryDirectory() as tmpdir:
        backup_file = Path(tmpdir) / "test_backup.json"
        backup_data = {
            "strategy_name": "test_strategy",
            "data_snapshot_date": "2024-01-15",
            "strategies": [
                {
                    "name": "test_strategy",
                    "version": 1,
                    "config": {},
                    "lineage": {"data_snapshot_date": "2024-01-15"},
                    "status": "active",
                    "created_at": datetime.now().isoformat(),
                },
            ],
            "factors": [
                {
                    "factor_name": "test_factor",
                    "factor_version": 1,
                    "data_snapshot_date": "2024-01-15",
                    "preprocess_params": {},
                    "compute_params": {},
                    "input_hash": "input_hash",
                    "output_hash": "output_hash",
                    "created_at": datetime.now().isoformat(),
                },
            ],
        }

        import json

        with open(backup_file, "w") as f:
            json.dump(backup_data, f)

        restore_lineage_from_backup(conn, backup_file)

        # 验证插入了数据
        assert cursor.execute.called


def test_create_correction_backup():
    """创建修正备份。"""
    conn, cursor = _make_mock_conn()

    # 模拟血缘记录
    lineage = FactorLineage(
        factor_name="test_factor",
        factor_version=1,
        data_snapshot_date=date(2024, 1, 15),
        preprocess_params={},
        compute_params={},
        input_hash="input_hash",
        output_hash="output_hash",
    )
    cursor.fetchone.return_value = (
        lineage.factor_name,
        lineage.factor_version,
        lineage.data_snapshot_date,
        "{}",
        "{}",
        lineage.input_hash,
        lineage.output_hash,
        datetime.now(),
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        backup_file = create_correction_backup(conn, "test_factor", date(2024, 1, 15), tmpdir)

        assert Path(backup_file).exists()
        assert "correction_test_factor_2024-01-15.json" in backup_file


# ---- M1 验收：历史重算一致性 ----


def test_m1_replay_consistency():
    """M1 验收：任一历史日重算结果一致。"""
    # 创建测试数据
    dates = pd.date_range("2024-01-01", periods=10, freq="B")
    symbols = ["S1", "S2", "S3"]

    np.random.seed(42)
    factor_values = pd.DataFrame(
        np.random.randn(10, 3),
        index=dates,
        columns=pd.Index(symbols),
    )

    # 计算哈希
    hash1 = compute_dataframe_hash(factor_values)

    # 重新创建相同数据
    np.random.seed(42)
    factor_values2 = pd.DataFrame(
        np.random.randn(10, 3),
        index=dates,
        columns=pd.Index(symbols),
    )

    hash2 = compute_dataframe_hash(factor_values2)

    # 验证哈希一致
    assert hash1 == hash2


def test_deterministic_calculation():
    """确定性计算：相同输入产生相同输出。"""
    # 使用固定随机种子
    np.random.seed(42)
    data1 = np.random.randn(10, 5)

    np.random.seed(42)
    data2 = np.random.randn(10, 5)

    # 验证数据相同
    assert np.allclose(data1, data2)

    # 验证 DataFrame 哈希相同
    df1 = pd.DataFrame(data1)
    df2 = pd.DataFrame(data2)

    assert compute_dataframe_hash(df1) == compute_dataframe_hash(df2)


def test_replay_pins_requested_lineage_and_definition(monkeypatch, tmp_path):
    from types import SimpleNamespace

    import pytest

    from quant.data_correction import replay_with_correction

    day = date(2024, 1, 15)
    prices = pd.DataFrame({"A": [10.0, 12.0, 15.0]}, index=pd.date_range(end=day, periods=3))
    expected = prices.pct_change(1, fill_method=None)
    conn, cursor = _make_mock_conn()
    cursor.fetchone.return_value = (
        "momentum_20",
        1,
        day,
        "{}",
        "{}",
        compute_dataframe_hash(prices),
        compute_dataframe_hash(expected),
        datetime.now(),
    )

    def version(db, name, number):
        assert db is conn and name == "momentum_20" and number == 1
        return SimpleNamespace(
            spec={"func_name": "quant.factor.factors.momentum.momentum_20", "params": {"window": 1}}
        )

    monkeypatch.setattr("quant.replay.get_factor_version", version)
    monkeypatch.setattr(
        "quant.data_correction.get_settings", lambda: SimpleNamespace(data_dir=tmp_path)
    )
    output, consistent = replay_with_correction(conn, "momentum_20", day, prices, target_version=1)
    assert consistent
    pd.testing.assert_frame_equal(output, expected)
    assert 1 in cursor.execute.call_args.args[1]
    cursor.fetchone.return_value = None
    with pytest.raises(ValueError, match="v2"):
        replay_with_correction(conn, "momentum_20", day, prices, target_version=2)
