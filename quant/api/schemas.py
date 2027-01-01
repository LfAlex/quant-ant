"""API 请求/响应 Pydantic schema（与详细设计 §10.1 对齐）。"""

from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from quant.kline_training import TrainingPeriod
from quant.pipeline.daily import normalize_fund_flow_backfill_days


class CloneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    status: str = "draft"


class StrategyStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["draft", "active", "retired"]


class BacktestRunRequest(BaseModel):
    """提交回测：策略 ID + 可选的参数覆盖。"""

    model_config = ConfigDict(extra="forbid")

    strategy_id: int = Field(gt=0)
    cost_source_run_id: int | None = Field(default=None, gt=0)
    start: date | None = None
    end: date | None = None
    rebalance: Literal["daily", "weekly", "monthly"] = "monthly"
    fee: float | None = Field(default=None, ge=1.0, le=10.0)
    stamp: float | None = Field(default=None, ge=0, le=0.01)
    slippage: float | None = Field(default=None, ge=0, le=0.1)
    participation_cap: float | None = Field(default=None, gt=0, le=1)
    initial_cash: float | None = Field(default=None, gt=0)
    deal: Literal["T1_open", "current_bar"] | None = None
    dividend_tax_rate: float | None = Field(
        default=None, ge=0, lt=1, description="现金分红统一税率，默认 0"
    )
    adjust: str | None = Field(default=None, description="回测口径，仅允许 hfq；qfq 被拒绝")
    symbols: list[str] | None = None
    universe_index: str | None = Field(
        default=None, description="指数池代码，如 000300.SH；按回测起始日取历史成分"
    )
    all_market: bool = False
    confirm: bool = False

    @field_validator("adjust")
    @classmethod
    def _check_adjust(cls, value: str | None) -> str | None:
        if value is None or value == "hfq":
            return value
        from quant.data.adjust import AdjustModeForbidden

        if value == "qfq":
            raise AdjustModeForbidden("ADJUST_MODE_FORBIDDEN: 回测禁用前复权(qfq)，请使用 hfq")
        raise ValueError("回测口径固定为后复权(hfq)")

    @field_validator("universe_index")
    @classmethod
    def _check_universe_index(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip().upper()
        if not re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", text):
            raise ValueError(f"指数代码格式错误：{value}；示例 000300.SH")
        return text

    @model_validator(mode="after")
    def validate_scope(self):
        if self.cost_source_run_id and any(
            value is not None
            for value in (
                self.fee,
                self.stamp,
                self.slippage,
                self.participation_cap,
                self.dividend_tax_rate,
            )
        ):
            raise ValueError("引用历史成本版本时不能同时覆盖费用、滑点、参与率或分红税")
        if self.symbols and self.all_market:
            raise ValueError("symbols 与 all_market 不能同时指定")
        if self.universe_index and self.symbols:
            raise ValueError("universe_index 与 symbols 不能同时指定")
        if self.universe_index and self.all_market:
            raise ValueError("universe_index 与 all_market 不能同时指定")
        if self.all_market and not self.confirm:
            raise ValueError("全市场回测必须显式二次确认")
        return self


class ErrorResponse(BaseModel):
    detail: list[str] | str


class AgentChatRequest(BaseModel):
    session_id: str | None = None
    message: str = Field(min_length=1, max_length=2000)


class HealthResponse(BaseModel):
    status: str
    database: str
    data_dir: str | None = None
    detail: str | None = None


class StrategySummary(BaseModel):
    strategy_id: int
    name: str
    version: int
    status: str
    config_hash: str | None = None
    created_at: datetime | None = None
    origin: str = "manual"
    last_editor: str = "manual"
    origin_badge: str | None = None
    has_ai_factor: bool = False
    ai: dict[str, Any] | None = None


class StrategyDetail(StrategySummary):
    config: dict[str, Any] = Field(default_factory=dict)
    lineage: dict[str, Any] = Field(default_factory=dict)


class LibrarySavedStrategy(BaseModel):
    strategy_id: int
    name: str
    version: int
    status: str
    config_hash: str | None = None


class LibraryBacktestSummary(BaseModel):
    run_id: int | None = None
    status: str | None = None
    created_at: str | None = None
    total_return: float | None = None
    max_drawdown: float | None = None
    sharpe_ratio: float | None = None
    n_trades: int | None = None
    error: str | None = None


class StrategyLibraryEntry(BaseModel):
    strategy_id: str
    name: str
    grade: Literal["A", "B", "C"]
    status: Literal["supported", "degraded", "not_supported"]
    factor_names: list[str] = Field(default_factory=list)
    config_names: list[str] = Field(default_factory=list)
    params: list[str] = Field(default_factory=list)
    data_deps: list[str] = Field(default_factory=list)
    required_fields: list[str] = Field(default_factory=list)
    entry_timing: str = "close_next_open"
    degraded_reason: str | None = None
    note: str | None = None
    saved: LibrarySavedStrategy | None = None
    last_backtest: LibraryBacktestSummary | None = None


class StrategyLibrarySummary(BaseModel):
    total: int
    supported: int
    degraded: int
    not_supported: int
    by_grade: dict[str, int] = Field(default_factory=dict)


class StrategyLibraryResponse(BaseModel):
    summary: StrategyLibrarySummary
    entries: list[StrategyLibraryEntry] = Field(default_factory=list)


class StrategyParamSpec(BaseModel):
    key: str
    value: float | int
    unit: str
    description: str
    source: str


class SavedStrategyResponse(BaseModel):
    strategy_id: int
    name: str
    version: int
    config_hash: str
    created: bool


class SignalItem(BaseModel):
    rank: int | None = None
    symbol: str
    name: str = ""
    board: str | None = None
    concepts: list[str] = Field(default_factory=list)
    main_net_amount: float | None = None
    score: float | None = None
    weight: float | None = None
    reason_codes: list[Any] = Field(default_factory=list)
    factor_contributions: dict[str, Any] = Field(default_factory=dict)
    hit: dict[str, Any] | None = None


class SignalsResponse(BaseModel):
    strategy_id: int | None = None
    strategy_name: str | None = None
    trade_date: str | None = None
    signals: list[SignalItem] = Field(default_factory=list)
    market_summary: dict[str, int] = Field(default_factory=dict)
    # 当日因输入整列无值而被跳过的硬过滤：非空即榜单宽于配置，不可直接采信
    filter_unavailable: list[str] = Field(default_factory=list)


class HitTrackingResponse(BaseModel):
    strategy_id: int
    summary: list[dict[str, Any]] = Field(default_factory=list)
    timeseries: list[dict[str, Any]] = Field(default_factory=list)


class ConfirmItem(BaseModel):
    trade_date: str
    strategy_id: int
    strategy_name: str | None = None
    symbol: str
    candidate_reason: list[Any] = Field(default_factory=list)
    conditions: dict[str, Any] = Field(default_factory=dict)
    stats: dict[str, Any] = Field(default_factory=dict)
    realized: dict[str, Any] | None = None


class ConfirmResponse(BaseModel):
    trade_date: str
    strategy_id: int | None = None
    items: list[ConfirmItem] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)


class FactorSummary(BaseModel):
    factor_id: int
    name: str
    display_name: str
    description: str
    category: str
    func_name: str
    version: int = 1
    status: str = "active"
    source_type: Literal["manual", "system", "ai"] = "system"
    params: dict[str, Any] = Field(default_factory=dict)
    preprocess: list[Any] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    rule_version: str | None = None
    data_missing_flags: list[str] = Field(default_factory=list)
    origin: str = "system"
    last_editor: str = "manual"
    origin_badge: str | None = None
    has_ai_factor: bool = False


def _required_display_text(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("不能为空白")
    return stripped


class FactorCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=4000)
    category: Literal["tech", "fundamental", "capital", "alt"]
    func_name: str = Field(min_length=3, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    preprocess: list[str] = Field(default_factory=list)
    status: Literal["active", "review", "retired"] = "active"

    @field_validator("display_name", "description")
    @classmethod
    def validate_display_text(cls, value: str) -> str:
        return _required_display_text(value)


class FactorUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=64)
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, min_length=1, max_length=4000)
    category: Literal["tech", "fundamental", "capital", "alt"] | None = None
    func_name: str | None = Field(default=None, min_length=3, max_length=64)
    params: dict[str, Any] | None = None
    preprocess: list[str] | None = None
    status: Literal["active", "review", "retired"] | None = None

    @field_validator("display_name", "description")
    @classmethod
    def validate_display_text(cls, value: str | None) -> str | None:
        return _required_display_text(value) if value is not None else None


class FactorLifecycleFactor(BaseModel):
    factor_name: str
    category: str | None = None
    version: int | None = None
    status: str
    pinned: bool = False
    pin_reason: str | None = None


class FactorLifecycleEvent(BaseModel):
    factor_name: str
    as_of: str | None = None
    from_status: str
    to_status: str
    action: str
    strategy_id: int | None = None
    old_weight: float | None = None
    new_weight: float | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    reason: str | None = None
    pinned: bool = False


class FactorLifecycleResponse(BaseModel):
    factors: list[FactorLifecycleFactor] = Field(default_factory=list)
    log: list[FactorLifecycleEvent] = Field(default_factory=list)


class FactorRegistryResponse(BaseModel):
    total: int
    active: int
    factors: list[FactorSummary] = Field(default_factory=list)


class FactorICResponse(BaseModel):
    factor: FactorSummary
    available: bool = False
    ic_stats: list[dict[str, Any]] = Field(default_factory=list)
    decile_returns: list[dict[str, Any]] = Field(default_factory=list)
    decile_returns_by_period: list[dict[str, Any]] = Field(default_factory=list)
    decay_curve: list[dict[str, Any]] = Field(default_factory=list)
    rolling_ic: list[dict[str, Any]] = Field(default_factory=list)
    rolling_ir: list[dict[str, Any]] = Field(default_factory=list)
    review_flags: list[dict[str, Any]] = Field(default_factory=list)
    parameter_plateau: list[dict[str, Any]] = Field(default_factory=list)


class BacktestRunSummary(BaseModel):
    run_id: int
    strategy_id: int
    strategy_name: str | None = None
    status: str
    params: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] | None = None
    result_path: str | None = None
    created_at: str | None = None
    error: str | None = None


class BacktestRunsResponse(BaseModel):
    runs: list[BacktestRunSummary] = Field(default_factory=list)


class BacktestSubmitResponse(BaseModel):
    cost_budget: dict[str, Any] | None = None
    run_id: int | None = None
    status: str
    task_id: int | None = None


class BacktestReportResponse(BaseModel):
    run: BacktestRunSummary
    metrics: dict[str, Any] = Field(default_factory=dict)
    nav: list[dict[str, Any]] = Field(default_factory=list)
    trades: list[dict[str, Any]] = Field(default_factory=list)
    exit_rules: dict[str, Any] | None = None
    exit_reasons: dict[str, int] = Field(default_factory=dict)
    symbol_stats: list[dict[str, Any]] = Field(default_factory=list)
    validation: dict[str, Any] | None = None


class ReplayResponse(BaseModel):
    trade_date: str
    market: dict[str, int] = Field(default_factory=dict)
    limit_pool: list[dict[str, Any]] = Field(default_factory=list)
    top_traders: list[dict[str, Any]] = Field(default_factory=list)


class LimitUpReviewResponse(BaseModel):
    trade_date: str
    empty: bool = False
    summary: dict[str, Any] = Field(default_factory=dict)
    curve: list[dict[str, Any]] = Field(default_factory=list)
    ladder: list[dict[str, Any]] = Field(default_factory=list)
    leaders: list[dict[str, Any]] = Field(default_factory=list)
    break_list: list[dict[str, Any]] = Field(default_factory=list)
    seal_quality: dict[str, Any] = Field(default_factory=dict)


class TopTradersReviewResponse(BaseModel):
    trade_date: str
    empty: bool = False
    summary: dict[str, Any] = Field(default_factory=dict)
    seats: list[dict[str, Any]] = Field(default_factory=list)
    symbols: list[dict[str, Any]] = Field(default_factory=list)
    categories: list[dict[str, Any]] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)


class VolumeReviewResponse(BaseModel):
    trade_date: str
    empty: bool = False
    summary: dict[str, Any] = Field(default_factory=dict)
    burst: list[dict[str, Any]] = Field(default_factory=list)
    turnover: list[dict[str, Any]] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)


class SentimentReviewResponse(BaseModel):
    trade_date: str
    empty: bool = False
    summary: dict[str, Any] = Field(default_factory=dict)
    five_stage: dict[str, Any] = Field(default_factory=dict)
    thermometer: dict[str, Any] = Field(default_factory=dict)
    advance_decline: dict[str, Any] = Field(default_factory=dict)
    margin: dict[str, Any] = Field(default_factory=dict)
    limit_stats: dict[str, Any] = Field(default_factory=dict)
    curve: list[dict[str, Any]] = Field(default_factory=list)


class MarketOverviewResponse(BaseModel):
    trade_date: str
    empty: bool = False
    indexes: list[dict[str, Any]] = Field(default_factory=list)
    breadth: dict[str, Any] = Field(default_factory=dict)
    industries: list[dict[str, Any]] = Field(default_factory=list)
    industry_fund_flow: dict[str, Any] = Field(default_factory=dict)
    national_team_proxy: dict[str, Any] = Field(default_factory=dict)
    limit_stats: dict[str, Any] = Field(default_factory=dict)
    sentiment: dict[str, Any] = Field(default_factory=dict)


class MarketVolumeResponse(BaseModel):
    start: str
    end: str
    dates: list[str] = Field(default_factory=list)
    series: dict[str, list[float]] = Field(default_factory=dict)
    unit: str = "亿元"


class LineageResponse(BaseModel):
    strategy_id: int
    name: str
    version: int
    status: str = "draft"
    config_hash: str | None = None
    data_snapshot_date: str | None = None
    lineage: dict[str, Any] = Field(default_factory=dict)
    factors: list[dict[str, Any]] = Field(default_factory=list)
    corrections: list[dict[str, Any]] = Field(default_factory=list)


class LineageReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy_id: int = Field(gt=0)
    data_snapshot_date: date | None = None


class LineageReplayResponse(LineageResponse):
    consistent: bool | None = None
    notes: list[str] = Field(default_factory=list)


class CorrectionsResponse(BaseModel):
    corrections: list[dict[str, Any]] = Field(default_factory=list)


class ExplainRequest(BaseModel):
    """请求一段解释；payload 为结构化数值，不参与信号计算。"""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["selection", "backtest", "market"]
    payload: dict[str, Any] = Field(default_factory=dict)


class ExplanationResponse(BaseModel):
    kind: str
    text: str
    source: Literal["llm", "template"]
    cached: bool = False
    reason: str | None = None
    disclaimer: str


class TcaSummaryResponse(BaseModel):
    """TCA 日/周聚合；非 live 来源不得表述为真实成交质量。"""

    period_type: str
    period: dict[str, Any]
    source: str | None = None
    sources: list[str] = Field(default_factory=list)
    scope: str
    is_real_execution_quality: bool
    metrics: dict[str, Any] = Field(default_factory=dict)
    buckets: list[dict[str, Any]] = Field(default_factory=list)
    by_source: dict[str, Any] = Field(default_factory=dict)
    confidence: dict[str, Any] = Field(default_factory=dict)
    disclaimer: str


class NotifyChannelInfo(BaseModel):
    """通道描述：target 已脱敏，不含 token/query。"""

    name: str
    target: str = ""


class NotifyChannelsResponse(BaseModel):
    channels: list[NotifyChannelInfo] = Field(default_factory=list)
    routes: dict[str, list[str]] = Field(default_factory=dict)


class NotifyTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str = Field(min_length=1, max_length=32)


class NotifyTestResponse(BaseModel):
    channel: str
    ok: bool
    detail: str = ""
    latency_ms: int = 0


class DecisionReportResponse(BaseModel):
    """决策仪表盘：卡片字段由后端规则决定，前端只渲染不重算。"""

    trade_date: str
    generated_at: str | None = None
    market: dict[str, Any] = Field(default_factory=dict)
    strategies: list[dict[str, Any]] = Field(default_factory=list)
    cards: list[dict[str, Any]] = Field(default_factory=list)
    data_quality: dict[str, Any] = Field(default_factory=dict)


class DecisionHistoryItem(BaseModel):
    trade_date: str
    cards: int = 0
    degraded: int = 0
    focus: int = 0
    watch: int = 0
    avoid: int = 0


class NewsItemResponse(BaseModel):
    """一条新闻/公告；`published_at` 是数据自身时间，API 已按 PIT 过滤。"""

    news_id: int
    symbol: str | None = None
    kind: str
    provider: str
    source: str | None = None
    title: str
    summary: str | None = None
    url: str | None = None
    published_at: str
    fetched_at: str
    dedupe_hash: str


class NewsListResponse(BaseModel):
    items: list[NewsItemResponse] = Field(default_factory=list)
    count: int = 0


class PipelineRunStartRequest(BaseModel):
    """触发日终主链路（票 63）；`force` 仅绕过交易日校验。"""

    model_config = ConfigDict(extra="forbid")

    trade_date: date
    mode: Literal["manual", "scheduled"] = "manual"
    force: bool = False
    fund_flow_backfill_days: int = 0

    @field_validator("fund_flow_backfill_days", mode="before")
    @classmethod
    def validate_fund_flow_backfill_days(cls, value: Any) -> int:
        return normalize_fund_flow_backfill_days(value)


class PipelineRunStarted(BaseModel):
    run_id: int | None = None
    trade_date: str
    mode: str
    status: str
    task_id: int | None = None


class TaskCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template: Literal[
        "daily_ingest",
        "daily_pipeline",
        "strategy_backtest",
        "replay_ingest",
        "board_refresh",
        "index_refresh",
        "anchor_check",
        "social_ingest",
        "social_watch",
        "walk_forward",
    ]
    params: dict[str, Any] = Field(default_factory=dict)
    run_at: datetime | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class BacktestBatchCreateRequest(BacktestRunRequest):
    strategy_id: int | None = Field(default=None, gt=0)
    all_strategies: bool = False
    run_at: datetime | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_strategies(self):
        if self.all_strategies and self.cost_source_run_id is not None:
            raise ValueError("成本快照仅可复跑原策略")
        if self.all_strategies == (self.strategy_id is not None):
            raise ValueError("请指定 strategy_id，或设置 all_strategies=true")
        if self.all_strategies and not self.confirm:
            raise ValueError("全策略回测必须显式二次确认")
        if not self.all_market and not self.symbols and not self.universe_index:
            raise ValueError("请指定 symbols / universe_index，或使用 all_market=true 并二次确认")
        return self


class TaskDefinitionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=160)
    template: Literal[
        "daily_ingest",
        "daily_pipeline",
        "replay_ingest",
        "board_refresh",
        "index_refresh",
        "anchor_check",
        "social_ingest",
        "social_watch",
        "walk_forward",
    ]
    params: dict[str, Any] = Field(default_factory=dict)
    schedule_type: Literal["now", "once", "daily", "weekly", "monthly"] = "now"
    run_at: datetime | None = None
    schedule_time: time | None = None
    date_offset: int | None = Field(default=None, ge=-30, le=30)
    date_rule: Literal["trading_day", "calendar_day", "workday", "fixed"] = "trading_day"
    fixed_date: date | None = None
    weekdays: list[int] | None = None
    month_day: int | None = None
    auto_retry_limit: int | None = Field(default=None, ge=0, le=20)
    auto_retry_interval_seconds: int = Field(default=300, ge=0, le=86400)
    depends_on_definition_ids: list[int] = Field(default_factory=list)
    daily_time: time | None = None
    trade_date_offset: int | None = Field(default=None, ge=-30, le=30)


class BacktestDefinitionCreateRequest(BacktestBatchCreateRequest):
    name: str = Field(max_length=160)
    schedule_type: Literal["now", "once"] = "now"
    depends_on_definition_ids: list[int] = Field(default_factory=list)


class TaskDefinitionUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=160)
    params: dict[str, Any] | None = None
    schedule_type: Literal["now", "once", "daily", "weekly", "monthly"] | None = None
    run_at: datetime | None = None
    schedule_time: time | None = None
    date_offset: int | None = Field(default=None, ge=-30, le=30)
    date_rule: Literal["trading_day", "calendar_day", "workday", "fixed"] | None = None
    fixed_date: date | None = None
    weekdays: list[int] | None = None
    month_day: int | None = None
    enabled: bool | None = None
    auto_retry_limit: int | None = Field(default=None, ge=0, le=20)
    auto_retry_interval_seconds: int | None = Field(default=None, ge=0, le=86400)
    depends_on_definition_ids: list[int] | None = None
    daily_time: time | None = None
    trade_date_offset: int | None = Field(default=None, ge=-30, le=30)


class TaskDefinitionRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_date: date | None = None


class TaskDefinitionResponse(BaseModel):
    definition_id: int
    name: str
    kind: str
    params: dict[str, Any] = Field(default_factory=dict)
    schedule_type: str
    run_at: datetime | None = None
    schedule_time: time | None = None
    date_offset: int = 0
    date_rule: str = "trading_day"
    fixed_date: date | None = None
    weekdays: list[int] = Field(default_factory=list)
    month_day: int | None = None
    auto_retry_limit: int = 0
    auto_retry_interval_seconds: int = 300
    depends_on_definition_ids: list[int] = Field(default_factory=list)
    enabled: bool
    next_run_at: datetime | None = None
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime
    latest_task_id: int | None = None
    latest_task_status: str | None = None
    latest_task_run_at: datetime | None = None
    latest_task_finished_at: datetime | None = None


class TaskDefinitionMutationResponse(BaseModel):
    definition: TaskDefinitionResponse
    tasks: list[TaskRunResponse] = Field(default_factory=list)


class TaskDefinitionBatchResponse(BaseModel):
    definitions: list[TaskDefinitionResponse] = Field(default_factory=list)
    tasks: list[TaskRunResponse] = Field(default_factory=list)
    created: int = 0


class TaskBatchResponse(BaseModel):
    tasks: list[TaskRunResponse] = Field(default_factory=list)
    created: int = 0
    reused: int = 0


class TaskRunResponse(BaseModel):
    task_id: int
    name: str
    kind: str
    template: str
    status: str
    params: dict[str, Any] = Field(default_factory=dict)
    progress_current: int = 0
    progress_total: int | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    source_type: str | None = None
    source_id: str | None = None
    parent_task_id: int | None = None
    definition_id: int | None = None
    depends_on_definition_ids: list[int] = Field(default_factory=list)
    dependency_waiting: bool = False
    dependency_wait_reason: str | None = None
    occurrence_key: str | None = None
    auto_retry_limit: int = 0
    auto_retry_interval_seconds: int = 300
    retry_root_task_id: int | None = None
    retry_attempt: int = 0
    next_retry_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    run_at: datetime
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime


class TaskWorkItemResponse(BaseModel):
    work_item_id: int
    task_id: int
    unit_key: str
    channel: str
    status: str
    row_count: int | None = None
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    source_task_id: int | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime


class TaskLogResponse(BaseModel):
    log_id: int
    task_id: int
    level: str
    message: str
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class PipelineRunSummary(BaseModel):
    run_id: int
    trade_date: str
    data_snapshot_date: str
    mode: str
    status: str
    started_at: str
    finished_at: str | None = None
    error: str | None = None
    steps_summary: dict[str, str] = Field(default_factory=dict)


class PipelineStepResponse(BaseModel):
    name: str
    status: str
    attempts: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class PipelineRunDetail(PipelineRunSummary):
    steps: list[PipelineStepResponse] = Field(default_factory=list)


class SymbolSearchHit(BaseModel):
    symbol: str
    name: str
    board: str | None = None
    matched_by: str


class ReportIndexItem(BaseModel):
    trade_date: str
    has_decision: bool = False
    has_weekly: bool = False
    has_monthly: bool = False


class WatchlistGroup(BaseModel):
    group_id: int
    name: str
    is_default: bool = False
    item_count: int = 0
    created_at: str | None = None


class WatchlistGroupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)


class WatchlistGroupDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["move", "remove"] = "move"


class WatchlistSignal(BaseModel):
    trade_date: str | None = None
    strategy_id: int
    strategy_name: str = ""
    rank: int
    score: float | None = None
    weight: float | None = None


class WatchlistDecision(BaseModel):
    trade_date: str | None = None
    conclusion: str | None = None
    trend: str | None = None
    close: float | None = None
    levels: dict[str, Any] = Field(default_factory=dict)
    strategy_name: str | None = None
    rank: int | None = None


class WatchlistNews(BaseModel):
    count_7d: int = 0
    latest_title: str | None = None
    latest_at: str | None = None


class WatchlistLlm(BaseModel):
    trade_date: str | None = None
    status: str
    conclusion: str | None = None


class WatchlistItem(BaseModel):
    symbol: str
    name: str = ""
    board: str | None = None
    group_id: int | None = None
    group_name: str | None = None
    note: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    close: float | None = None
    prev_close: float | None = None
    pct_change: float | None = None
    signal: WatchlistSignal | None = None
    decision: WatchlistDecision | None = None
    news: WatchlistNews = Field(default_factory=WatchlistNews)
    llm: WatchlistLlm | None = None


class WatchlistResponse(BaseModel):
    as_of: str
    items: list[WatchlistItem] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    group_id: int | None = None
    groups: list[WatchlistGroup] = Field(default_factory=list)


class WatchlistAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, max_length=32)
    note: str | None = Field(default=None, max_length=200)
    group_id: int | None = Field(default=None, gt=0)


class WatchlistPreviewRequest(BaseModel):
    kind: Literal["xlsx", "png", "jpeg"]
    encoded: str = Field(min_length=1, max_length=5_333_336)


class WatchlistImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=20000)
    group_id: int | None = Field(default=None, gt=0)


class WatchlistAddedItem(BaseModel):
    symbol: str
    name: str = ""


class WatchlistAddResponse(WatchlistAddedItem):
    note: str | None = None
    created: bool = False


class WatchlistAmbiguous(BaseModel):
    token: str
    candidates: list[str] = Field(default_factory=list)


class WatchlistImportResponse(BaseModel):
    added: list[WatchlistAddedItem] = Field(default_factory=list)
    existing: list[WatchlistAddedItem] = Field(default_factory=list)
    unknown: list[str] = Field(default_factory=list)
    ambiguous: list[WatchlistAmbiguous] = Field(default_factory=list)


class KlineTrainingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: Literal["day", "week", "month"] = "day"
    total_bars: Literal[60, 90, 150] = 150


class KlineTrainingActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["buy", "sell", "hold"]
    expected_revision: int = Field(ge=0)
    period: TrainingPeriod | None = None
    position: Literal["full", "half", "third", "quarter"] = "full"


class KlineTrainingFinishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=0)
    # 结算时回传当前视图周期，避免前端被重置回初始日线
    period: TrainingPeriod | None = None


class KlineDrawingPoint(BaseModel):
    model_config = ConfigDict(extra="ignore")

    timestamp: int
    value: float


class KlineDrawing(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=64)
    points: list[KlineDrawingPoint] = Field(min_length=1, max_length=20)


class KlineDrawingsResponse(BaseModel):
    drawings: list[KlineDrawing] = Field(default_factory=list)


class KlineDrawingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    drawings: list[KlineDrawing] = Field(default_factory=list, max_length=300)


class KlineTrainingBar(BaseModel):
    index: int
    seq: int
    cursor: int
    training_index: int | None = None
    training_day_start: int | None = None
    training_day_end: int | None = None
    is_partial: bool | None = None
    date: str | None = None
    time: str | None = None
    datetime: str | None = None
    minute_cursor: int | None = None
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    amount: float | None = None
    turnover_rate: float | None = None
    pct_change: float | None = None
    change: float | None = None
    dif: float | None = None
    dea: float | None = None
    macd: float | None = None
    k: float | None = None
    d: float | None = None
    j: float | None = None
    rsi: float | None = None
    boll_mid: float | None = None
    boll_upper: float | None = None
    boll_lower: float | None = None
    ma: dict[str, float | None] = Field(default_factory=dict)


class KlineTrainingBarPage(BaseModel):
    bars: list[KlineTrainingBar]
    has_more_before: bool
    has_more_after: bool


class KlineTrainingChipPoint(BaseModel):
    price: float
    weight_pct: float


class KlineTrainingChipDistribution(BaseModel):
    cursor: int
    revision: int
    points: list[KlineTrainingChipPoint]
    latest_close: float | None = None
    average_cost: float | None = None
    profit_ratio_pct: float | None = None
    window: int
    adjust: Literal["raw"]
    estimated: bool
    method: str


class KlineTrainingAccount(BaseModel):
    initial_cash: float
    cash: float
    quantity: int
    last_price: float
    market_value: float
    floating_pnl: float
    total_equity: float
    avg_cost: float = 0.0
    training_return_pct: float
    position_pct: float


class KlineTrainingActionItem(BaseModel):
    decision_index: int
    execution_index: int
    revealed_index: int
    seq: int
    action_seq: int | None = None
    decision_minute_cursor: int | None = None
    execution_minute_cursor: int | None = None
    revealed_minute_cursor: int | None = None
    period: TrainingPeriod
    action: Literal["buy", "sell", "hold"]
    forced: bool = False
    price_source: Literal["open", "close"] | None = None
    price: float | None = None
    quantity: int
    fees: dict[str, float] = Field(default_factory=dict)
    cash_after: float
    quantity_after: int
    equity_after: float


class KlineTrainingIdentity(BaseModel):
    symbol: str
    name: str


class KlineTrainingCareerSettlement(BaseModel):
    settlement_id: int
    session_id: str
    cycle_no: int
    training_return_pct: float
    balance_before: float
    settled_balance: float
    balance_after: float
    reset_reason: Literal["bankruptcy", "windfall"] | None = None
    settled_at: str


class KlineTrainingCareerResponse(BaseModel):
    balance: float
    cycle_no: int
    loss_count: int
    bankruptcy_count: int
    windfall_count: int
    initial_balance: float
    bankruptcy_threshold: float
    windfall_threshold: float
    updated_at: str


class KlineTrainingSessionResponse(BaseModel):
    session_id: str
    status: Literal["active", "finished"]
    period: TrainingPeriod
    period_mode: Literal["switchable", "fixed"]
    revision: int
    current_index: int
    minute_cursor: int | None = None
    snapshot_version: int
    visible_count: int
    total_bars: int
    initial_visible_bars: int
    has_context: bool
    next_available: dict[str, bool]
    bars: list[KlineTrainingBar]
    account: KlineTrainingAccount
    actions: list[KlineTrainingActionItem]
    equity_curve: list[dict[str, Any]]
    identity: KlineTrainingIdentity | None = None
    result: dict[str, Any] | None = None
    career_settlement: KlineTrainingCareerSettlement | None = None
    config: dict[str, Any]
    created_at: str
    updated_at: str
    finished_at: str | None = None


class KlineTrainingSessionSummary(BaseModel):
    session_id: str
    status: Literal["active", "finished"]
    period: TrainingPeriod
    period_mode: Literal["switchable", "fixed"]
    revision: int
    visible_count: int
    total_bars: int
    action_count: int
    identity: KlineTrainingIdentity | None = None
    result: dict[str, Any] | None = None
    career_settlement: KlineTrainingCareerSettlement | None = None
    start_date: str | None = None
    end_date: str | None = None
    created_at: str
    updated_at: str
    finished_at: str | None = None


class PaperPortfolioSummary(BaseModel):
    """模拟组合列表项（P0）。"""

    portfolio_id: int
    strategy_id: int
    name: str
    status: str
    initial_cash: float
    window_days: int
    start_date: date | None = None
    end_date: date | None = None
    nav_updated_at: datetime | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    latest_nav: float | None = None
    latest_drawdown: float | None = None
    position_count: int = 0


class PaperNavPoint(BaseModel):
    trade_date: date
    nav: float
    benchmark_nav: float | None = None
    drawdown: float


class PaperPositionItem(BaseModel):
    symbol: str
    name: str | None = None
    industry: str | None = None
    quantity: int
    avg_cost: float | None = None
    last_price: float | None = None
    market_value: float | None = None
    weight: float | None = None


class PaperTradeItem(BaseModel):
    signal_date: date
    trade_date: date
    symbol: str
    side: Literal["buy", "sell"]
    quantity: int
    price: float
    fee: float
    amount: float
    reason: str | None = None
    signal_reason: str | None = None
    cost: float | None = None
    pnl: float | None = None
    holding_days: int | None = None


class PaperSymbolItem(BaseModel):
    """组合内参与过的个股汇总（持仓中 / 已清仓）。"""

    symbol: str
    name: str | None = None
    status: Literal["holding", "closed"]
    first_trade_date: date
    last_trade_date: date
    trades: int
    buys: int
    sells: int
    realized_pnl: float
    open_pnl: float | None = None
    total_pnl: float
    return_pct: float | None = None
    fee_total: float = 0.0
    avg_holding_days: float | None = None
    quantity: int = 0
    avg_cost: float | None = None
    last_price: float | None = None
    market_value: float | None = None
    weight: float | None = None


class PaperPortfolioDetail(PaperPortfolioSummary):
    nav: list[PaperNavPoint] = Field(default_factory=list)
    positions: list[PaperPositionItem] = Field(default_factory=list)
    trades: list[PaperTradeItem] = Field(default_factory=list)
    latest_trade_date: date | None = None
    symbols: list[PaperSymbolItem] = Field(default_factory=list)


class PaperRebuildResponse(BaseModel):
    trade_date: date | None = None
    portfolios: int
    nav_days: int
    failures: list[dict[str, Any]] = Field(default_factory=list)
    items: list[dict[str, Any]] = Field(default_factory=list)


class StrategyHealthItem(BaseModel):
    """策略体检结果（P0-2）。"""

    strategy_id: int
    strategy_name: str
    portfolio_id: int | None = None
    status: Literal["ok", "watch", "alert"]
    score: float | None = None
    as_of: date
    metrics: dict[str, Any] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)
    updated_at: datetime


class StrategyHealthEvaluateResponse(BaseModel):
    evaluated: int
    ok: int
    watch: int
    alert: int
    alerts_emitted: int


class WalkForwardRun(BaseModel):
    """策略 walk-forward 复验记录（P2-9）。"""

    wf_id: int
    strategy_id: int
    strategy_name: str
    status: Literal["running", "done", "failed", "cancelled"]
    params: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    task_id: int | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    folds: list[dict[str, Any]] = Field(default_factory=list)


class AlertItem(BaseModel):
    """站内提醒事件（P0-2；P1-4 提醒中心复用）。"""

    alert_id: int
    created_at: datetime
    kind: str
    severity: Literal["info", "warning", "critical"]
    source: str
    source_ref: str | None = None
    trade_date: date | None = None
    title: str
    body: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    read_at: datetime | None = None
    delivered: dict[str, Any] = Field(default_factory=dict)


class AlertListResponse(BaseModel):
    items: list[AlertItem] = Field(default_factory=list)
    unread: int = 0


class AlertReadResponse(BaseModel):
    updated: int


class BriefMarket(BaseModel):
    empty: bool = False
    headline: str = ""
    indexes: list[dict[str, Any]] = Field(default_factory=list)
    breadth: dict[str, Any] = Field(default_factory=dict)
    limit_stats: dict[str, Any] = Field(default_factory=dict)
    stage: str | None = None
    trend: str | None = None
    thermometer: float | None = None


class BriefPortfolioItem(BaseModel):
    portfolio_id: int
    strategy_id: int
    name: str
    as_of: date | None = None
    nav: float | None = None
    day_return: float | None = None
    drawdown: float | None = None


class BriefPortfolios(BaseModel):
    count: int = 0
    avg_day_return: float | None = None
    worst_drawdown: float | None = None
    items: list[BriefPortfolioItem] = Field(default_factory=list)


class BriefHealthItem(BaseModel):
    strategy_id: int
    strategy_name: str = ""
    portfolio_id: int | None = None
    status: Literal["ok", "watch", "alert"]
    score: float | None = None
    as_of: date | None = None
    reasons: list[str] = Field(default_factory=list)


class BriefHealth(BaseModel):
    counts: dict[str, int] = Field(default_factory=dict)
    items: list[BriefHealthItem] = Field(default_factory=list)


class BriefPipelineLatest(BaseModel):
    run_id: int
    trade_date: date
    status: str
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class BriefPipeline(BaseModel):
    latest: BriefPipelineLatest | None = None
    warn_steps: list[str] = Field(default_factory=list)
    failed_steps: list[str] = Field(default_factory=list)
    lag_days: int = 0
    failed_tasks_24h: int = 0


class BriefAlertItem(BaseModel):
    alert_id: int
    kind: str
    severity: Literal["info", "warning", "critical"]
    title: str
    created_at: datetime


class BriefAlerts(BaseModel):
    unread: int = 0
    unread_other: int = 0
    items: list[BriefAlertItem] = Field(default_factory=list)


class BriefTodo(BaseModel):
    todo_id: str
    severity: Literal["info", "warning", "critical"]
    text: str
    link: str | None = None


class DailyBriefResponse(BaseModel):
    trade_date: date
    generated_at: datetime
    market: BriefMarket
    portfolios: BriefPortfolios
    health: BriefHealth
    pipeline: BriefPipeline
    alerts: BriefAlerts
    todos: list[BriefTodo] = Field(default_factory=list)


class DataQualityCheckItem(BaseModel):
    key: str
    name: str
    category: str
    status: Literal["ok", "warn", "fail", "skip"]
    detail: str
    latest: str | None = None
    expected: str | None = None
    metric: float | None = None


class DataQualitySummary(BaseModel):
    status: Literal["ok", "warn", "fail"]
    ok: int = 0
    warn: int = 0
    fail: int = 0
    skip: int = 0


class DataQualityResponse(BaseModel):
    trade_date: date
    generated_at: datetime
    summary: DataQualitySummary
    categories: dict[str, str] = Field(default_factory=dict)
    checks: list[DataQualityCheckItem] = Field(default_factory=list)


class AlertRuleItem(BaseModel):
    rule_key: str
    name: str
    kind: str
    severity: Literal["info", "warning", "critical"]
    enabled: bool
    params: dict[str, Any] = Field(default_factory=dict)
    updated_at: datetime | None = None


class AlertRuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class AlertRulesRunResponse(BaseModel):
    evaluated: int = 0
    emitted: int = 0
    skipped: int = 0


class AlertSubscriptionsResponse(BaseModel):
    available_channels: list[str] = Field(default_factory=list)
    kinds: list[str] = Field(default_factory=list)
    subscriptions: dict[str, list[str]] = Field(default_factory=dict)


class AlertSubscriptionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channels: list[str] = Field(default_factory=list)
