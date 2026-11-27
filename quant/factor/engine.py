"""FactorEngine 抽象与本地实现。

规格：详细设计 §6.1 — 每因子一个 Python 函数，注册装饰器写入 PG，
compute 输出 date×symbol 截面值表（NaN 不填充）。
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import pandas as pd
from psycopg.connection import Connection

from quant.factor.preprocess import apply_preprocess
from quant.factor.registry import CATEGORY_TECH, FactorSpec, get_factor_by_name, register_factor


def bar_reference(data: FactorData) -> pd.DataFrame | None:
    """判定「当日有没有 bar」用哪个面板：不复权收盘价即原始 bar 行本身。

    raw_close 与 qfq_close 都是同一批日线行 pivot 出来的，存在性口径一致，
    前者缺失（只喂了复权价的调用方）时退回后者。
    """
    for name in ("raw_close", "qfq_close"):
        panel = getattr(data, name, None)
        if isinstance(panel, pd.DataFrame) and not panel.empty:
            return panel
    return None


def mask_missing_bar(values: pd.DataFrame, reference: pd.DataFrame | None) -> pd.DataFrame:
    """当日无 bar 的格子一律置 NaN（票 54）。

    量价因子有三种机制能把停牌日写成有值：`pct_change` 的 pad 填充、`ewm` 跳过 NaN
    沿用上一状态、`rolling(min_periods<window)` 拿窗口均值冒充今日。掩码放在预处理
    之前，幽灵样本因此也不进截面统计（winsorize/zscore/中性化/分位）。
    """
    if values.empty or reference is None or reference.empty:
        return values
    return values.where(reference.reindex_like(values).notna())


@dataclass
class FactorData:
    """因子计算输入数据。

    由引擎根据 QueryAdapter 拉取并组装。
    """

    qfq_close: pd.DataFrame = field(default_factory=pd.DataFrame)  # date × symbol
    qfq_open: pd.DataFrame = field(default_factory=pd.DataFrame)
    qfq_high: pd.DataFrame = field(default_factory=pd.DataFrame)
    qfq_low: pd.DataFrame = field(default_factory=pd.DataFrame)
    raw_close: pd.DataFrame = field(default_factory=pd.DataFrame)
    raw_open: pd.DataFrame = field(default_factory=pd.DataFrame)
    raw_high: pd.DataFrame = field(default_factory=pd.DataFrame)
    raw_low: pd.DataFrame = field(default_factory=pd.DataFrame)
    is_st: pd.DataFrame = field(default_factory=pd.DataFrame)
    volume: pd.DataFrame = field(default_factory=pd.DataFrame)
    amount: pd.DataFrame = field(default_factory=pd.DataFrame)
    turnover_rate: pd.DataFrame = field(default_factory=pd.DataFrame)
    pe_ttm: pd.DataFrame = field(default_factory=pd.DataFrame)
    pb: pd.DataFrame = field(default_factory=pd.DataFrame)
    roe: pd.DataFrame = field(default_factory=pd.DataFrame)
    profit_yoy: pd.DataFrame = field(default_factory=pd.DataFrame)
    industry: pd.DataFrame = field(default_factory=pd.DataFrame)
    circ_mv: pd.DataFrame = field(default_factory=pd.DataFrame)
    margin_bal: pd.DataFrame = field(default_factory=pd.DataFrame)
    limit_pool: pd.DataFrame = field(default_factory=pd.DataFrame)  # pool_type, consec_boards, etc.
    lhb_net: pd.DataFrame = field(default_factory=pd.DataFrame)  # 龙虎榜净买额
    main_net_flow: pd.DataFrame = field(default_factory=pd.DataFrame)  # 主力净流入
    # snap_date, concept_name, symbol
    concept_member: pd.DataFrame = field(default_factory=pd.DataFrame)
    extra: dict[str, Any] = field(default_factory=dict)


FactorFunc = Callable[[FactorData, dict[str, Any]], pd.DataFrame]


@runtime_checkable
class FactorEngine(Protocol):
    """因子引擎协议：策略与前端只认因子名。"""

    def register(self, spec: FactorSpec) -> int:
        """注册因子，返回 factor_id。"""
        ...

    def compute(
        self,
        factor_name: str,
        data: FactorData,
    ) -> pd.DataFrame:
        """计算因子截面值（date × symbol），NaN 不填充。"""
        ...

    def compute_with_preprocess(
        self,
        factor_name: str,
        data: FactorData,
    ) -> pd.DataFrame:
        """计算因子 + 量价类无 bar 掩码 + 执行注册表中的预处理流水线。"""
        ...


class LocalFactorEngine:
    """本地因子引擎实现。

    通过 func_name 动态加载因子函数，注册/查询走 PG factor_registry。
    """

    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._func_cache: dict[str, FactorFunc] = {}

    def register(self, spec: FactorSpec) -> int:
        return register_factor(self._conn, spec)

    def compute(
        self,
        factor_name: str,
        data: FactorData,
    ) -> pd.DataFrame:
        spec = get_factor_by_name(self._conn, factor_name)
        if spec is None:
            raise ValueError(f"因子 {factor_name!r} 未注册")
        if spec.status != "active":
            raise ValueError(f"因子 {factor_name!r} 状态为 {spec.status}，不可计算")

        func = self._load_func(spec.func_name)
        result = func(data, spec.params)

        if not isinstance(result, pd.DataFrame):
            raise TypeError(f"因子 {factor_name!r} 函数应返回 DataFrame，实际返回 {type(result)}")

        return result

    def compute_with_preprocess(
        self,
        factor_name: str,
        data: FactorData,
    ) -> pd.DataFrame:
        spec = get_factor_by_name(self._conn, factor_name)
        if spec is None:
            raise ValueError(f"因子 {factor_name!r} 未注册")

        raw = self.compute(factor_name, data)
        if spec.category == CATEGORY_TECH:
            raw = mask_missing_bar(raw, bar_reference(data))
        if not spec.preprocess:
            return raw

        return apply_preprocess(raw, spec.preprocess, data)

    def _load_func(self, func_name: str) -> FactorFunc:
        if func_name in self._func_cache:
            return self._func_cache[func_name]

        module_path, _, func_attr = func_name.rpartition(".")
        if not module_path:
            raise ValueError(f"func_name 格式错误: {func_name!r}，应为 module.func")

        module = importlib.import_module(module_path)
        func = getattr(module, func_attr)
        if not callable(func):
            raise TypeError(f"{func_name!r} 不是可调用对象")

        typed_func: FactorFunc = func  # type: ignore[assignment]
        self._func_cache[func_name] = typed_func
        return typed_func


def register_factor_decorator(
    name: str,
    category: str,
    display_name: str,
    description: str,
    params: dict[str, Any] | None = None,
    preprocess: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> Callable[[FactorFunc], FactorFunc]:
    """因子注册装饰器：标注元数据，实际注册需调用 engine.register()。

    中文名称和详细说明是代码因子的必填展示元数据；装饰器只负责标注，
    装饰器将 spec 附加到函数的 _factor_spec 属性上。
    """
    display_name = display_name.strip()
    description = description.strip()
    if not display_name:
        raise ValueError(f"因子 {name!r} 的中文名称不能为空")
    if not description:
        raise ValueError(f"因子 {name!r} 的详细说明不能为空")

    def decorator(func: FactorFunc) -> FactorFunc:
        spec = FactorSpec(
            name=name,
            category=category,
            func_name=f"{func.__module__}.{func.__qualname__}",
            display_name=display_name,
            description=description,
            params=params or {},
            preprocess=preprocess or [],
            metadata=metadata or {},
        )
        func._factor_spec = spec  # type: ignore[attr-defined]
        return func

    return decorator
