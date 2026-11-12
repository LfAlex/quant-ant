"""API 请求/响应 Pydantic schema（与详细设计 §10.1 对齐）。"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class CloneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    status: str = "draft"


class BacktestRunRequest(BaseModel):
    """提交回测：策略 ID + 可选的参数覆盖。"""

    model_config = ConfigDict(extra="forbid")

    strategy_id: int = Field(gt=0)
    start: date | None = None
    end: date | None = None
    rebalance: Literal["daily", "weekly", "monthly"] = "monthly"
    fee: float | None = Field(default=None, ge=0, le=0.01)
    stamp: float | None = Field(default=None, ge=0, le=0.01)
    slippage: float | None = Field(default=None, ge=0, le=0.1)
    participation_cap: float | None = Field(default=None, gt=0, le=1)
    initial_cash: float | None = Field(default=None, gt=0)
    deal: Literal["T1_open", "current_bar"] | None = None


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


class StrategyDetail(StrategySummary):
    config: dict[str, Any] = Field(default_factory=dict)
    lineage: dict[str, Any] = Field(default_factory=dict)


class SavedStrategyResponse(BaseModel):
    strategy_id: int
    name: str
    version: int
    config_hash: str
    created: bool


class SignalItem(BaseModel):
    rank: int
    symbol: str
    score: float
    weight: float
    reason_codes: list[Any] = Field(default_factory=list)
    factor_contributions: dict[str, Any] = Field(default_factory=dict)
    hit: dict[str, Any] | None = None


class SignalsResponse(BaseModel):
    strategy_id: int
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
    category: str
    func_name: str
    version: int = 1
    status: str = "active"
    params: dict[str, Any] = Field(default_factory=dict)
    preprocess: list[Any] = Field(default_factory=list)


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
    ic_stats: list[dict[str, Any]] = Field(default_factory=list)
    decile_returns: list[dict[str, Any]] = Field(default_factory=list)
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
    run_id: int
    status: str


class BacktestReportResponse(BaseModel):
    run: BacktestRunSummary
    metrics: dict[str, Any] = Field(default_factory=dict)
    nav: list[dict[str, Any]] = Field(default_factory=list)
    trades: list[dict[str, Any]] = Field(default_factory=list)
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
    limit_stats: dict[str, Any] = Field(default_factory=dict)
    sentiment: dict[str, Any] = Field(default_factory=dict)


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


class PipelineRunStarted(BaseModel):
    run_id: int
    trade_date: str
    mode: str
    status: str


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
    levels: dict[str, float | None] = Field(default_factory=dict)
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


class WatchlistAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, max_length=32)
    note: str | None = Field(default=None, max_length=200)


class WatchlistImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=20000)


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
