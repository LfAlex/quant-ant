"""历史重放服务。

按血缘锁定输入可重放任意历史日的计算，确保 byte 级一致性（含重启进程后）。
数据修正触发血缘版本变化，旧版本结果仍可重放。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from psycopg.connection import Connection

from quant.factor.engine import FactorData, LocalFactorEngine, bar_reference, mask_missing_bar
from quant.factor.preprocess import apply_preprocess
from quant.factor.registry import CATEGORY_TECH, get_factor_by_name
from quant.factor.versions import get_factor_version
from quant.lineage import (
    FactorLineage,
    StrategyLineage,
    compute_dataframe_hash,
    get_factor_lineage,
    get_strategy_lineage,
    record_factor_lineage,
    record_strategy_lineage,
)


class ReplayService:
    """历史重放服务。"""

    def __init__(self, conn: Connection, data_dir: Path):
        self.conn = conn
        self.data_dir = data_dir
        self.engine = LocalFactorEngine(conn)

    def replay_factor(
        self,
        factor_name: str,
        replay_date: date,
        input_data: pd.DataFrame,
        *,
        factor_version: int | None = None,
    ) -> tuple[pd.DataFrame, bool]:
        """重放因子计算。

        Args:
            factor_name: 因子名称
            replay_date: 重放日期
            input_data: 输入数据

        Returns:
            (output, is_consistent): 计算结果和是否一致
        """
        # 获取血缘记录
        lineage = get_factor_lineage(
            self.conn, factor_name, replay_date, factor_version=factor_version
        )
        if not lineage:
            suffix = f" v{factor_version}" if factor_version is not None else ""
            raise ValueError(f"No lineage found for {factor_name}{suffix} on {replay_date}")

        # 验证输入数据哈希
        input_hash = compute_dataframe_hash(input_data)
        if lineage.input_hash and input_hash != lineage.input_hash:
            return pd.DataFrame(), False

        version = get_factor_version(self.conn, factor_name, lineage.factor_version)
        spec = version.spec
        func_name = spec.get("func_name")
        if not func_name:
            raise ValueError(f"{factor_name} v{lineage.factor_version} 缺少可重放的函数定义")
        factor_data = FactorData(hfq_close=input_data)
        compute = self.engine._load_func(func_name)
        output = compute(factor_data, dict(lineage.compute_params or spec.get("params") or {}))
        if not isinstance(output, pd.DataFrame):
            raise TypeError(f"{factor_name} 因子函数应返回 DataFrame")
        if "steps" in lineage.preprocess_params:
            if spec.get("category") == CATEGORY_TECH:
                output = mask_missing_bar(output, bar_reference(factor_data))
            steps = lineage.preprocess_params["steps"]
            if steps:
                output = apply_preprocess(output, steps, factor_data)

        # 验证输出哈希
        output_hash = compute_dataframe_hash(output)
        is_consistent = lineage.output_hash == output_hash

        return output, is_consistent

    def replay_strategy(
        self,
        strategy_name: str,
        strategy_version: int,
        replay_date: date,
        input_data: dict[str, pd.DataFrame],
    ) -> tuple[dict[str, Any], bool]:
        """重放策略计算。

        Args:
            strategy_name: 策略名称
            strategy_version: 策略版本
            replay_date: 重放日期
            input_data: 输入数据字典 {factor_name: dataframe}

        Returns:
            (result, is_consistent): 计算结果和是否一致
        """
        # 获取策略血缘
        lineage = get_strategy_lineage(self.conn, strategy_name, strategy_version)
        if not lineage:
            raise ValueError(
                f"No lineage found for {strategy_name} v{strategy_version} on {replay_date}"
            )

        # 验证输入数据哈希
        input_hash = self._compute_dict_hash(input_data)
        if lineage.input_hash and input_hash != lineage.input_hash:
            return {}, False

        # 重算所有因子
        factor_results = {}
        all_consistent = True

        for factor_name, factor_version in lineage.factor_versions.items():
            if factor_name not in input_data:
                all_consistent = False
                continue

            output, is_consistent = self.replay_factor(
                factor_name, replay_date, input_data[factor_name], factor_version=factor_version
            )
            factor_results[factor_name] = output
            if not is_consistent:
                all_consistent = False

        # 执行策略计算（这里简化为因子加权）
        result = self._compute_strategy(lineage, factor_results)

        # 验证输出哈希
        output_hash = self._compute_dict_hash(result)
        if lineage.output_hash and output_hash != lineage.output_hash:
            all_consistent = False

        return result, all_consistent

    def record_factor_calculation(
        self,
        factor_name: str,
        calc_date: date,
        input_data: pd.DataFrame,
        output_data: pd.DataFrame,
        preprocess_params: dict[str, Any] | None = None,
        compute_params: dict[str, Any] | None = None,
    ) -> int:
        """记录因子计算血缘。

        Args:
            factor_name: 因子名称
            calc_date: 计算日期
            input_data: 输入数据
            output_data: 输出数据
            preprocess_params: 预处理参数
            compute_params: 计算参数

        Returns:
            lineage_id
        """
        # 获取因子版本
        spec = get_factor_by_name(self.conn, factor_name)
        if not spec:
            raise ValueError(f"Factor {factor_name} not registered")

        # 计算哈希
        input_hash = compute_dataframe_hash(input_data)
        output_hash = compute_dataframe_hash(output_data)

        # 创建血缘记录
        lineage = FactorLineage(
            factor_name=factor_name,
            factor_version=spec.version,
            data_snapshot_date=calc_date,
            preprocess_params=preprocess_params or {},
            compute_params=compute_params or {},
            input_hash=input_hash,
            output_hash=output_hash,
        )

        return record_factor_lineage(self.conn, lineage)

    def record_strategy_calculation(
        self,
        strategy_name: str,
        strategy_version: int,
        calc_date: date,
        factor_versions: dict[str, int],
        factor_lineages: dict[str, FactorLineage],
        params: dict[str, Any],
        seed: int,
        input_data: dict[str, pd.DataFrame],
        output_data: dict[str, Any],
    ) -> int:
        """记录策略计算血缘。

        Args:
            strategy_name: 策略名称
            strategy_version: 策略版本
            calc_date: 计算日期
            factor_versions: 因子版本字典
            factor_lineages: 因子血缘字典
            params: 策略参数
            seed: 随机种子
            input_data: 输入数据
            output_data: 输出数据

        Returns:
            strategy_id
        """
        # 计算哈希
        input_hash = self._compute_dict_hash(input_data)
        output_hash = self._compute_dict_hash(output_data)

        # 创建血缘记录
        lineage = StrategyLineage(
            strategy_name=strategy_name,
            strategy_version=strategy_version,
            data_snapshot_date=calc_date,
            factor_versions=factor_versions,
            factor_lineages=factor_lineages,
            params=params,
            seed=seed,
            input_hash=input_hash,
            output_hash=output_hash,
        )

        return record_strategy_lineage(self.conn, lineage)

    def _compute_dict_hash(self, data: dict[str, Any]) -> str:
        """计算字典数据的哈希。"""
        # 将所有 DataFrame 转换为哈希
        hash_parts = []
        for key in sorted(data.keys()):
            value = data[key]
            if isinstance(value, pd.DataFrame):
                hash_parts.append(f"{key}:{compute_dataframe_hash(value)}")
            elif isinstance(value, dict):
                hash_parts.append(f"{key}:{self._compute_dict_hash(value)}")
            else:
                hash_parts.append(f"{key}:{json.dumps(value, sort_keys=True, default=str)}")

        combined = "|".join(hash_parts)
        import hashlib

        return hashlib.sha256(combined.encode()).hexdigest()

    def _compute_strategy(
        self,
        lineage: StrategyLineage,
        factor_results: dict[str, pd.DataFrame],
    ) -> dict[str, Any]:
        """执行策略计算（简化版）。"""
        # 这里应该实现实际的策略逻辑
        # 简化为返回因子结果的加权平均
        params = lineage.params
        weights = params.get("weights", {})

        if not factor_results:
            return {}

        # 假设所有因子结果的形状相同
        first_factor = next(iter(factor_results.values()))
        result = pd.DataFrame(0.0, index=first_factor.index, columns=first_factor.columns)

        for factor_name, factor_data in factor_results.items():
            weight = weights.get(factor_name, 1.0 / len(factor_results))
            result += factor_data * weight

        return {"scores": result.to_dict()}

    def verify_replay_consistency(
        self,
        factor_name: str,
        replay_date: date,
        input_data: pd.DataFrame,
        expected_output: pd.DataFrame,
    ) -> bool:
        """验证重放一致性。

        Args:
            factor_name: 因子名称
            replay_date: 重放日期
            input_data: 输入数据
            expected_output: 期望输出

        Returns:
            是否一致
        """
        output, is_consistent = self.replay_factor(factor_name, replay_date, input_data)

        if not is_consistent:
            return False

        # 比较输出
        if output.shape != expected_output.shape:
            return False

        # 使用 numpy 的 allclose 比较浮点数
        return np.allclose(
            output.values,
            expected_output.values,
            rtol=1e-10,
            atol=1e-10,
            equal_nan=True,
        )
