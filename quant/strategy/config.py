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
from quant.strategy.params import resolve_params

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
    weighting: Literal["fixed", "equal", "ic_weighted", "bandit"] = "fixed"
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


class StopCondition(BaseModel):
    """单个止损条件；join 表示与上一条件的关系（首个条件固定为 and）。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["pct", "candle_low", "donchian_10", "atr", "structure", "ma_break", "box_break"]
    join: Literal["and", "or"] = "and"


class TakeProfitCondition(BaseModel):
    """单个止盈条件；join 表示与上一条件的关系（首个条件固定为 and）。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["fixed_r", "trailing", "climax_exit"]
    join: Literal["and", "or"] = "and"


class ExitRules(BaseModel):
    """持仓退出规则；配置后回测按「买入持有到规则触发」运行。

    - stop_loss_mode：pct=按持仓均价百分比止损；candle_low=按买入前最近一根
      阳线（收盘高于开盘）的最低价止损，找不到阳线时回退到 stop_loss 百分比；
      donchian_10=海龟离场，昨日收盘跌破前 donchian_window 日最低价则次日开盘卖出；
      atr=入场价 − atr_stop_mult × ATR(atr_window)；structure=入场前 structure_lookback
      日摆动低点与前阳线低点取低，再减 structure_stop_beta × ATR；
      ma_break=收盘连续跌破均线（可留 ATR 缓冲）次日开盘卖出；
      box_break=收盘跌破箱体下沿（可留 ATR 缓冲）次日开盘卖出
    - stop_loss：相对持仓均价的止损跌幅（0.08 = 8%），各结构止损模式下作为兜底
    - stop_lookback：candle_low 模式下向前寻找阳线的最大交易日数
    - donchian_window：donchian_10 模式下回看的最低价格窗口（不含昨日）
    - atr_stop_mult：atr 模式止损距离的 ATR 倍数（手册短线 1.5、波段 2.5）
    - atr_window：ATR 计算窗口（默认 14）
    - structure_lookback：structure 模式摆动低点回看交易日数
    - structure_stop_beta：structure 模式在结构低点下方再留的 ATR 缓冲（手册 0.3–0.5）
    - ma_break_window / ma_break_confirm_days：均线周期与连续跌破确认天数
    - ma_break_atr_beta：均线破位需低于 MA − β×ATR，0 表示只看均线
    - box_lookback / box_break_atr_beta：箱体回看天数与箱底下方的 ATR 缓冲
    - trailing_take_profit：none=不跟踪；breakeven=浮盈 ≥1R 后止损上移至成本；
      atr=吊灯止损 max(入场后最高价) − trailing_atr_mult × ATR（次日生效）；
      ratchet=浮盈 ≥1R 上移至成本、≥2R 切吊灯，只上移不下移
    - trailing_atr_mult：atr 跟踪止损的 ATR 倍数
    - time_stop_requires_below_1r：为真时最长持有仅在浮盈未达 1R 时触发
    - climax_exit：爆量滞涨/顶背驰条件止盈（须配合 exit_stack 或止盈条件启用）
    - climax_*：爆量（量比或成交量 z-score）与滞涨/背驰判定参数
    - exit_stack：启用分层仲裁的退出条件列表；None=保持旧顺序与旧行为
    - stop_loss_conditions / take_profit_conditions：多条件退出；每项含类型与 join。
      join=and 表示与上一条件同时满足，or 表示或（开启新组）；组内与、组间或，
      因此首项之外全部 and 等价旧「全部触发」，全部 or 等价「任一触发」。
      为空（None）时沿用 stop_loss_mode 与 take_profit_r/trailing_take_profit/climax_exit
      的单条件口径；空列表表示该组已清空，保存接口会要求止损、止盈各至少一条。
      止盈条件取值：fixed_r=固定 R 目标、trailing=跟踪止盈、
      climax_exit=爆量滞涨/顶背驰止盈。最长持有仍是独立时间退出，不参与与/或
    - d_max：ATR% 准入上限（0.15 = 15%），超过只过滤信号、不改变仓位；None=不过滤
    - take_profit_r：止盈 = 均价 + R ×（均价 - 止损价），依赖止损价可计算
    - max_holding_days：自买入起最长持有交易日数
    - cooldown_days：退出后再次入选 TopN 时，冷却期内不重新买入
    """

    model_config = ConfigDict(extra="forbid")

    stop_loss_mode: Literal[
        "pct", "candle_low", "donchian_10", "atr", "structure", "ma_break", "box_break"
    ] = "pct"
    stop_loss_conditions: list[StopCondition] | None = None
    take_profit_conditions: list[TakeProfitCondition] | None = None
    stop_loss: float | None = Field(default=None, gt=0, le=0.5)
    stop_lookback: int = Field(default=10, ge=1, le=60)
    donchian_window: int = Field(default=10, ge=2, le=120)
    atr_stop_mult: float = Field(default=2.0, gt=0, le=10)
    atr_window: int = Field(default=14, ge=5, le=120)
    structure_lookback: int = Field(default=20, ge=2, le=120)
    structure_stop_beta: float = Field(default=0.4, ge=0, le=1)
    ma_break_window: int = Field(default=20, ge=2, le=250)
    ma_break_confirm_days: int = Field(default=1, ge=1, le=10)
    ma_break_atr_beta: float = Field(default=0.3, ge=0, le=2)
    box_lookback: int = Field(default=20, ge=2, le=250)
    box_break_atr_beta: float = Field(default=0.5, ge=0, le=2)
    trailing_take_profit: Literal["none", "breakeven", "atr", "ratchet"] = "none"
    trailing_atr_mult: float = Field(default=2.0, gt=0, le=10)
    time_stop_requires_below_1r: bool = False
    climax_exit: bool = False
    climax_volume_ratio: float = Field(default=2.5, gt=1, le=20)
    climax_volume_z: float = Field(default=3.0, ge=0, le=10)
    climax_stall_gain: float = Field(default=0.01, ge=0, le=0.2)
    climax_shadow_ratio: float = Field(default=2.0, gt=0, le=20)
    climax_divergence_lookback: int = Field(default=20, ge=2, le=120)
    exit_stack: (
        list[
            Literal[
                "ma_break",
                "box_break",
                "climax_exit",
                "trailing",
                "stop_loss",
                "take_profit",
                "donchian_exit",
                "max_holding",
            ]
        ]
        | None
    ) = None
    d_max: float | None = Field(default=None, gt=0, le=0.5)
    take_profit_r: float | None = Field(default=None, gt=0, le=20)
    max_holding_days: int | None = Field(default=None, ge=1, le=504)
    cooldown_days: int = Field(default=0, ge=0, le=120)

    @field_validator("exit_stack")
    @classmethod
    def _check_exit_stack(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        duplicates = sorted({item for item in v if v.count(item) > 1})
        if duplicates:
            raise ValueError(f"exit_stack 条件重复：{duplicates}")
        return v

    @field_validator("stop_loss_conditions", "take_profit_conditions")
    @classmethod
    def _check_mode_lists(cls, v: list[Any] | None, info) -> list[Any] | None:
        if v is None:
            return v
        # 允许整组清空（由「至少保留一个止损/止盈或最长持有」兜底校验），只拦重复类型
        modes = [condition.mode for condition in v]
        duplicates = sorted({mode for mode in modes if modes.count(mode) > 1})
        if duplicates:
            raise ValueError(f"{info.field_name} 条件重复：{duplicates}")
        return v

    def effective_stop_conditions(self) -> list[StopCondition]:
        """本次生效的止损条件；旧配置回落到单值 stop_loss_mode。"""
        if self.stop_loss_conditions is not None:
            return list(self.stop_loss_conditions)
        return [StopCondition(mode=self.stop_loss_mode)]

    def effective_take_profit_conditions(self) -> list[TakeProfitCondition]:
        """本次生效的止盈条件；旧配置由固定 R/跟踪/爆量三个开关推导。"""
        if self.take_profit_conditions is not None:
            return list(self.take_profit_conditions)
        conditions: list[TakeProfitCondition] = []
        if self.take_profit_r is not None:
            conditions.append(TakeProfitCondition(mode="fixed_r"))
        if self.trailing_take_profit != "none":
            conditions.append(TakeProfitCondition(mode="trailing"))
        if self.climax_exit:
            conditions.append(TakeProfitCondition(mode="climax_exit"))
        return conditions

    def effective_stop_modes(self) -> list[str]:
        return [condition.mode for condition in self.effective_stop_conditions()]

    def effective_take_profit_modes(self) -> list[str]:
        return [condition.mode for condition in self.effective_take_profit_conditions()]

    def uses_multi_exit(self) -> bool:
        return self.stop_loss_conditions is not None or self.take_profit_conditions is not None

    @model_validator(mode="after")
    def _check_rules(self) -> ExitRules:
        if self.exit_stack is not None and self.uses_multi_exit():
            raise ValueError(
                "exit_stack 与 stop_loss_conditions/take_profit_conditions 不能同时配置"
            )
        # 首个条件没有「前一条」，统一按 and 处理，避免歧义配置进入回测
        if self.stop_loss_conditions:
            self.stop_loss_conditions[0].join = "and"
        if self.take_profit_conditions:
            self.take_profit_conditions[0].join = "and"

        stops = self.effective_stop_modes()
        take_profits = self.effective_take_profit_modes()
        has_stop_source = self.stop_loss is not None or any(mode != "pct" for mode in stops)
        if self.stop_loss_conditions is not None and "pct" in stops and self.stop_loss is None:
            raise ValueError("多条件止损中的百分比止损需要 stop_loss")
        if self.take_profit_r is not None and not has_stop_source:
            raise ValueError("take_profit_r 需要同时配置 stop_loss（用于计算 R）")
        if self.trailing_take_profit in ("breakeven", "ratchet") and not has_stop_source:
            raise ValueError(
                f"{self.trailing_take_profit} 跟踪止损需要可计算的初始止损"
                "（stop_loss 或结构/ATR/均线/箱体止损）"
            )
        if (
            self.take_profit_r is not None
            and self.stop_loss is None
            and all(mode in ("ma_break", "box_break") for mode in stops)
        ):
            raise ValueError("均线/箱体止损配 take_profit_r 时需要 stop_loss 作为 R 基准")
        if "fixed_r" in take_profits and self.take_profit_r is None:
            raise ValueError("止盈条件 fixed_r 需要同时配置 take_profit_r")
        if "trailing" in take_profits and self.trailing_take_profit == "none":
            raise ValueError("止盈条件 trailing 需要选择 breakeven/atr/ratchet 之一")
        if self.take_profit_conditions is not None:
            if self.climax_exit != ("climax_exit" in take_profits):
                raise ValueError(
                    "climax_exit 开关与 take_profit_conditions 中的 climax_exit 必须同时配置"
                )
        elif self.climax_exit != ("climax_exit" in (self.exit_stack or [])):
            raise ValueError("climax_exit 开关与 exit_stack 中的 climax_exit 必须同时配置")
        if not has_stop_source and not take_profits and self.max_holding_days is None:
            raise ValueError("至少配置 stop_loss / take_profit_r / max_holding_days 之一")
        return self


class BacktestParams(BaseModel):
    """回测参数（随策略配置版本化）。"""

    model_config = ConfigDict(extra="forbid")

    start: date = date(2019, 1, 1)
    end: date = date(2025, 12, 31)
    benchmark: str = "000300.SH"
    deal: Literal["T1_open", "current_bar"] = "T1_open"
    fee: float = Field(
        default=1.0,
        ge=1.0,
        le=10.0,
        description="佣金乘子，基准费率来自制度参数时间表",
    )
    stamp: float = Field(
        default=0.0005,
        ge=0,
        le=0.01,
        description="已弃用，印花税按制度参数时间表",
    )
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
    degraded: bool = False
    degraded_reason: str | None = Field(default=None, max_length=64)
    entry_timing: Literal["close_next_open", "auction_925", "intraday"] = "close_next_open"
    auto_grade: Literal["A", "B", "C"] | None = None
    required_fields: list[str] = Field(default_factory=list)
    params: dict[str, float | int] = Field(default_factory=dict)
    factors: list[FactorWeight] = Field(min_length=1)
    filters: FilterConfig = Field(default_factory=FilterConfig)
    selection: SelectionConfig = Field(default_factory=SelectionConfig)
    portfolio: PortfolioConfig = Field(default_factory=PortfolioConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    confirm: ConfirmRules | None = None
    exit_rules: ExitRules | None = None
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

        try:
            resolve_params(self.params)
        except ValueError as exc:
            problems.append(str(exc))

        if problems:
            raise ValueError("；".join(problems))
        return self

    @property
    def factor_names(self) -> list[str]:
        return [f.name for f in self.factors]

    def to_dict(self) -> dict[str, Any]:
        """可 JSON 序列化的配置字典（日期转 ISO 字符串）。

        新增字段保持默认值时不出现在字典里，避免既有配置 hash 因升级而变化。
        """
        data = self.model_dump(mode="json")
        if self.entry_timing == "close_next_open":
            data.pop("entry_timing", None)
        if self.auto_grade is None:
            data.pop("auto_grade", None)
        if not self.required_fields:
            data.pop("required_fields", None)
        if not self.params:
            data.pop("params", None)
        return data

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
