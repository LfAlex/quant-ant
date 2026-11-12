"""策略配置：JSON 配置模型、校验与 schema。

规格：详细设计 §7.1 — 配置（universe/因子权重/过滤器/约束/回测参数）
经校验后编译为截面打分策略。未知因子名、权重和≠1、越界参数均给出可读错误。
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from quant.factor.preprocess import KNOWN_PREPROCESS_STEPS
from quant.lineage import compute_dict_hash

WEIGHT_SUM_TOLERANCE = 1e-6
VALID_BOARDS = ("主板", "创业板", "科创板", "北交所")
_BENCHMARK_PATTERN = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")


class StrategyConfigError(ValueError):
    """策略配置校验失败（消息可直接展示给用户）。"""


@lru_cache(maxsize=1)
def known_factor_names() -> frozenset[str]:
    """已注册因子名集合（扫描 quant.factor.factors 包，不依赖数据库）。"""
    import quant.factor.factors as factors_pkg

    names: set[str] = set()
    for module_info in pkgutil.iter_modules(factors_pkg.__path__):
        module = importlib.import_module(f"{factors_pkg.__name__}.{module_info.name}")
        for obj in vars(module).values():
            spec = getattr(obj, "_factor_spec", None)
            if spec is not None:
                names.add(spec.name)
    return frozenset(names)


class FactorWeight(BaseModel):
    """单个因子的权重与预处理配置。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    weight: float = Field(gt=0, le=1)
    pre: list[str] = Field(default_factory=list)

    @field_validator("pre")
    @classmethod
    def _check_pre_steps(cls, v: list[str]) -> list[str]:
        unknown = [step for step in v if step not in KNOWN_PREPROCESS_STEPS]
        if unknown:
            raise ValueError(f"未知预处理步骤 {unknown}，可选：{list(KNOWN_PREPROCESS_STEPS)}")
        return v


class FilterConfig(BaseModel):
    """股票池过滤器。布尔项 True = 允许该状态，False = 排除。"""

    model_config = ConfigDict(extra="forbid")

    board: list[str] | None = None
    st: bool = False
    suspend: bool = False
    limit: bool = False
    mktcap: tuple[float, float] | None = None  # 流通市值区间，单位亿元
    industry_exclude: list[str] = Field(default_factory=list)
    industry_include: list[str] | None = None
    roe_min: float | None = None
    debt_ratio_max: float | None = None
    factor_min: dict[str, float] = Field(default_factory=dict)
    factor_max: dict[str, float] = Field(default_factory=dict)

    @field_validator("board")
    @classmethod
    def _check_board(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        unknown = [b for b in v if b not in VALID_BOARDS]
        if unknown:
            raise ValueError(f"未知板块 {unknown}，可选：{list(VALID_BOARDS)}")
        return v

    @field_validator("factor_min", "factor_max")
    @classmethod
    def _check_factor_thresholds(cls, v: dict[str, float]) -> dict[str, float]:
        for name, value in v.items():
            if not name:
                raise ValueError("因子约束名不能为空")
            if value != value:  # NaN
                raise ValueError(f"因子 {name} 的约束阈值不能为 NaN")
        return v

    @model_validator(mode="after")
    def _check_factor_bounds(self) -> FilterConfig:
        overlap = set(self.factor_min) & set(self.factor_max)
        for name in sorted(overlap):
            if self.factor_min[name] > self.factor_max[name]:
                raise ValueError(
                    f"因子 {name} 的下限 {self.factor_min[name]} 大于上限 {self.factor_max[name]}"
                )
        return self

    @field_validator("mktcap")
    @classmethod
    def _check_mktcap(cls, v: tuple[float, float] | None) -> tuple[float, float] | None:
        if v is None:
            return v
        low, high = v
        if low < 0:
            raise ValueError("市值区间下限不能为负")
        if low >= high:
            raise ValueError(f"市值区间下限必须小于上限，当前 [{low}, {high}]")
        return v

    @field_validator("debt_ratio_max")
    @classmethod
    def _check_debt_ratio(cls, v: float | None) -> float | None:
        if v is not None and v <= 0:
            raise ValueError("负债率上限必须为正数")
        return v


class SelectionConfig(BaseModel):
    """选股与组合约束。"""

    model_config = ConfigDict(extra="forbid")

    top_n: int = Field(default=30, gt=0, le=500)
    max_weight: float = Field(default=1.0, gt=0, le=1)
    turnover_cap: float | None = Field(default=None, gt=0, le=1)
    weighting: Literal["fixed", "equal", "ic_weighted"] = "fixed"
    ic_lookback_days: int = Field(default=60, ge=5, le=504)


class PortfolioConfig(BaseModel):
    """组合优化器（票 40）：默认 IC 等权，不改变原行为。"""

    model_config = ConfigDict(extra="forbid")

    optimizer: Literal["ic_weight", "mean_variance", "risk_parity"] = "ic_weight"
    max_weight: float | None = Field(default=None, gt=0, le=1)
    turnover_cap: float | None = Field(default=None, gt=0, le=1)
    industry_max_weight: float | None = Field(default=None, gt=0, le=1)
    industry_max_deviation: float | None = Field(default=None, ge=0, le=1)
    risk_aversion: float = Field(default=1.0, gt=0, le=100)
    covariance_lookback_days: int = Field(default=60, ge=5, le=504)


class RiskConfig(BaseModel):
    """盘前风控阈值（票 43），传入 `PreTradeRisk.from_config` 生效。"""

    model_config = ConfigDict(extra="forbid")

    max_order_adv_ratio: float = Field(default=0.01, gt=0, le=1)
    max_stock_asset_ratio: float = Field(default=0.05, gt=0, le=1)
    max_industry_deviation: float = Field(default=0.10, ge=0, le=1)
    max_cancel_rate: float = Field(default=0.20, ge=0, le=1)
    max_daily_drawdown: float = Field(default=0.02, gt=0, le=1)


class ConfirmRules(BaseModel):
    """次日确认规则：阈值搜索空间与最小样本量。

    最终 open_gap_range / money_rate_min 由历史候选的次日收益统计生成，
    本模型只描述搜索范围与约束。
    """

    model_config = ConfigDict(extra="forbid")

    open_gap_bounds: tuple[float, float] = (-0.05, 0.08)
    money_rate_bounds: tuple[float, float] = (0.2, 3.0)
    min_history_samples: int = Field(default=20, ge=1, le=1000)
    hit_rate_floor: float = Field(default=0.45, ge=0, le=1)
    lookback_days: int = Field(default=120, ge=5, le=500)
    intraday_confirm: bool = True

    @field_validator("open_gap_bounds")
    @classmethod
    def _check_gap_bounds(cls, v: tuple[float, float]) -> tuple[float, float]:
        low, high = v
        if not (-0.5 <= low < high <= 0.5):
            raise ValueError(f"跳空区间需满足 -0.5 <= 下限 < 上限 <= 0.5，当前 [{low}, {high}]")
        return v

    @field_validator("money_rate_bounds")
    @classmethod
    def _check_money_rate_bounds(cls, v: tuple[float, float]) -> tuple[float, float]:
        low, high = v
        if not (0 <= low < high <= 20):
            raise ValueError(f"量比区间需满足 0 <= 下限 < 上限 <= 20，当前 [{low}, {high}]")
        return v


class BacktestParams(BaseModel):
    """回测参数（随策略配置版本化）。"""

    model_config = ConfigDict(extra="forbid")

    start: date = date(2019, 1, 1)
    end: date = date(2025, 12, 31)
    benchmark: str = "000300.SH"
    deal: Literal["T1_open", "current_bar"] = "T1_open"
    fee: float = Field(default=0.0003, ge=0, le=0.01)
    stamp: float = Field(default=0.0005, ge=0, le=0.01)
    slippage: float = Field(default=0.001, ge=0, le=0.1)
    participation_cap: float = Field(default=0.1, gt=0, le=1)
    initial_cash: float = Field(default=1_000_000, gt=0)

    @field_validator("benchmark")
    @classmethod
    def _check_benchmark(cls, v: str) -> str:
        if not _BENCHMARK_PATTERN.match(v):
            raise ValueError(f"基准代码格式应为 000300.SH 形式，收到 {v!r}")
        return v

    @model_validator(mode="after")
    def _check_date_range(self, info: ValidationInfo) -> BacktestParams:
        if self.start > self.end:
            raise ValueError(f"回测开始日 {self.start} 晚于结束日 {self.end}")
        return self


class StrategyConfig(BaseModel):
    """完整策略配置。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    universe: str = Field(default="全A可交易", min_length=1)
    style: Literal["swing", "short_term"] = "swing"
    factors: list[FactorWeight] = Field(min_length=1)
    filters: FilterConfig = Field(default_factory=FilterConfig)
    selection: SelectionConfig = Field(default_factory=SelectionConfig)
    portfolio: PortfolioConfig = Field(default_factory=PortfolioConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    confirm: ConfirmRules | None = None
    backtest: BacktestParams = Field(default_factory=BacktestParams)

    @field_validator("factors")
    @classmethod
    def _check_factor_names(cls, v: list[FactorWeight]) -> list[FactorWeight]:
        names = [f.name for f in v]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"因子重复：{duplicates}")
        return v

    @model_validator(mode="after")
    def _check_weights_and_catalog(self, info: ValidationInfo) -> StrategyConfig:
        problems: list[str] = []

        total = sum(f.weight for f in self.factors)
        if abs(total - 1.0) > WEIGHT_SUM_TOLERANCE:
            problems.append(f"因子权重之和必须为 1.0，当前为 {total:.6f}")

        context = info.context or {}
        known = context.get("known_factors") or known_factor_names()
        known_set = set(known)
        unknown = [f.name for f in self.factors if f.name not in known_set]
        if unknown:
            problems.append(f"未知因子 {unknown}，已注册因子：{sorted(known_set)}")

        constraints = set(self.filters.factor_min) | set(self.filters.factor_max)
        unknown_constraints = sorted(constraints - known_set)
        if unknown_constraints:
            problems.append(f"未知约束因子 {unknown_constraints}，已注册因子：{sorted(known_set)}")

        if self.style == "short_term" and self.confirm is None:
            problems.append("打板/短线策略（style=short_term）必须配置 confirm 次日确认规则")

        if problems:
            raise ValueError("；".join(problems))
        return self

    @property
    def factor_names(self) -> list[str]:
        return [f.name for f in self.factors]

    def to_dict(self) -> dict[str, Any]:
        """可 JSON 序列化的配置字典（日期转 ISO 字符串）。"""
        return self.model_dump(mode="json")

    @property
    def config_hash(self) -> str:
        return compute_dict_hash(self.to_dict())

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        known_factors: set[str] | frozenset[str] | None = None,
    ) -> StrategyConfig:
        """带可读错误信息的配置加载入口。"""
        context = {"known_factors": known_factors} if known_factors is not None else {}
        try:
            return cls.model_validate(dict(data), context=context)
        except ValidationError as exc:
            raise StrategyConfigError(_format_validation_error(exc)) from exc


def _format_validation_error(exc: ValidationError) -> str:
    lines = ["策略配置校验失败："]
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        lines.append(f"- {loc}: {err['msg']}")
    return "\n".join(lines)


def load_strategy_config(
    data: Mapping[str, Any],
    known_factors: set[str] | frozenset[str] | None = None,
) -> StrategyConfig:
    """从 JSON/字典加载并校验策略配置。"""
    return StrategyConfig.from_dict(data, known_factors=known_factors)


def validate_strategy_config(
    data: Mapping[str, Any],
    known_factors: set[str] | frozenset[str] | None = None,
) -> list[str]:
    """校验配置，返回错误列表（空列表 = 通过）。供 API 保存校验使用。"""
    try:
        load_strategy_config(data, known_factors=known_factors)
    except StrategyConfigError as exc:
        return [line.lstrip("- ") for line in str(exc).splitlines()[1:]]
    return []


def strategy_config_json_schema() -> dict[str, Any]:
    """JSON Schema（前端表单/保存校验共用）。"""
    return StrategyConfig.model_json_schema()


@dataclass(frozen=True)
class SavedStrategy:
    """strategy_config 表落库结果。"""

    strategy_id: int
    name: str
    version: int
    config_hash: str
    created: bool
