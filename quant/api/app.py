"""FastAPI 应用：选股/因子/回测/策略/复盘端点（详细设计 §10.1）。

仅本地使用：由 scripts/run_api.py 固定监听 127.0.0.1，无鉴权。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, cast

from fastapi import Body, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from quant.agent.loop import Agent, AgentClosed, AgentNotFound
from quant.api.repository import (
    Conflict,
    NotFound,
    PgRepository,
    Repository,
    RepositoryError,
)
from quant.api.schemas import (
    AgentChatRequest,
    BacktestReportResponse,
    BacktestRunRequest,
    BacktestRunsResponse,
    BacktestRunSummary,
    BacktestSubmitResponse,
    CloneRequest,
    ConfirmResponse,
    CorrectionsResponse,
    DecisionHistoryItem,
    DecisionReportResponse,
    ErrorResponse,
    ExplainRequest,
    ExplanationResponse,
    FactorICResponse,
    FactorLifecycleResponse,
    FactorRegistryResponse,
    FactorSummary,
    HealthResponse,
    HitTrackingResponse,
    LimitUpReviewResponse,
    LineageReplayRequest,
    LineageReplayResponse,
    LineageResponse,
    MarketOverviewResponse,
    NewsListResponse,
    NotifyChannelInfo,
    NotifyChannelsResponse,
    NotifyTestRequest,
    NotifyTestResponse,
    PipelineRunDetail,
    PipelineRunStarted,
    PipelineRunStartRequest,
    PipelineRunSummary,
    ReplayResponse,
    ReportIndexItem,
    SavedStrategyResponse,
    SentimentReviewResponse,
    SignalsResponse,
    StrategyDetail,
    StrategySummary,
    SymbolSearchHit,
    TcaSummaryResponse,
    TopTradersReviewResponse,
    VolumeReviewResponse,
    WatchlistAddRequest,
    WatchlistAddResponse,
    WatchlistImportRequest,
    WatchlistImportResponse,
    WatchlistResponse,
)
from quant.llm.explainer import Explainer
from quant.notify import KINDS, NotifyMessage, NotifyRouter, build_router
from quant.pipeline.service import (
    NonTradingDay,
    PipelineRunService,
    PipelineStartError,
    RunInProgress,
)
from quant.reporting.pdf import render_report_pdf
from quant.reporting.report import REPORT_KINDS, ReportError
from quant.strategy.config import StrategyConfigError, validate_strategy_config
from quant.strategy.feasibility import ThresholdInfeasible
from quant.strategy.store import VALID_STATUSES
from quant.tca import PERIODS, TCA_SOURCES, TcaError

API_HOST = "127.0.0.1"
DEFAULT_STATIC_DIR = Path("web/dist")
logger = logging.getLogger(__name__)

_ConfigBody = Annotated[dict[str, Any], Body(description="完整策略配置 JSON")]


def _repository_data_dir(repository: Any) -> Any:
    """读取仓储数据目录，不触发 FakeRepository 的防御性 __getattr__。"""
    instance_vars = getattr(repository, "__dict__", None)
    if isinstance(instance_vars, dict) and "data_dir" in instance_vars:
        return instance_vars["data_dir"]
    if "data_dir" in vars(type(repository)):
        return repository.data_dir
    return None


def create_app(
    repo: Repository | None = None,
    *,
    static_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    explainer: Explainer | None = None,
    notify_router: NotifyRouter | None = None,
    run_service: PipelineRunService | None = None,
    agent: Agent | None = None,
) -> FastAPI:
    """构造应用；测试注入 FakeRepository，生产默认 PgRepository。"""
    repository = repo if repo is not None else PgRepository(data_dir=data_dir)
    cache_root = Path(_repository_data_dir(repository) or data_dir or "data") / "llm_cache"
    explainer_instance = explainer or Explainer(cache_dir=cache_root)
    service = run_service or PipelineRunService(
        data_dir=_repository_data_dir(repository) or data_dir
    )
    agent_instance = agent or Agent(data_dir=_repository_data_dir(repository) or data_dir or "data")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if callable(getattr(type(repository), "recover_interrupted_backtests", None)):
            try:
                recovered = cast(Any, repository).recover_interrupted_backtests()
                if recovered:
                    logger.warning("服务重启：%d 个未完成回测已标记失败", recovered)
            except Exception:  # noqa: BLE001 - 恢复失败不阻塞启动
                logger.exception("恢复中断回测失败")
        yield

    app = FastAPI(
        title="quant-ant API",
        version="0.1.0",
        description="个人 A 股量化研究：榜单 / 因子 / 回测 / 策略 / 复盘",
        lifespan=lifespan,
    )

    _register_error_handlers(app)
    _register_routes(app, repository, explainer_instance, notify_router, service, agent_instance)
    _mount_frontend(app, static_dir)
    return app


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RepositoryError)
    async def _repository_error(_: Request, exc: RepositoryError) -> JSONResponse:
        status = 404 if isinstance(exc, NotFound) else 409 if isinstance(exc, Conflict) else 400
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    @app.exception_handler(StrategyConfigError)
    async def _config_error(_: Request, exc: StrategyConfigError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc).splitlines()},
        )

    # 票 53：阈值组合全市场无交集 ⇒ 拒绝安装/激活，明细随响应带出（不是 500）
    @app.exception_handler(ThresholdInfeasible)
    async def _infeasible_error(_: Request, exc: ThresholdInfeasible) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"detail": str(exc), "reports": exc.to_dict()},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=exc.headers,
        )


def _register_routes(
    app: FastAPI,
    repo: Repository,
    explainer: Explainer,
    notify_router: NotifyRouter | None = None,
    run_service: PipelineRunService | None = None,
    agent: Agent | None = None,
) -> None:
    def _router() -> NotifyRouter:
        if notify_router is not None:
            return notify_router
        from quant.core.config import get_settings

        return build_router(get_settings())

    @app.get("/api/notify/channels", response_model=NotifyChannelsResponse)
    def get_notify_channels() -> NotifyChannelsResponse:
        router = _router()
        routes: dict[str, list[str]] = {}
        for kind in KINDS:
            routes[kind] = (
                list(router.explicit_routes[kind])
                if kind in router.explicit_routes
                else router.resolve(kind)
            )
        return NotifyChannelsResponse(
            channels=[NotifyChannelInfo(**item) for item in router.describe()],
            routes=routes,
        )

    @app.post("/api/notify/test", response_model=NotifyTestResponse)
    def test_notify_channel(request: NotifyTestRequest) -> NotifyTestResponse:
        router = _router()
        if request.channel not in router.channel_names:
            raise HTTPException(status_code=404, detail=f"通知通道未配置：{request.channel}")
        result = router.channel(request.channel).send(
            NotifyMessage(
                kind="system_error",
                title="quant-ant 通知通道测试",
                text="这是一条通道连通性测试消息，无需处理。",
            )
        )
        return NotifyTestResponse(**result.to_dict())

    @app.post("/api/explain", response_model=ExplanationResponse)
    def explain(request: ExplainRequest) -> ExplanationResponse:
        try:
            result = explainer.explain(request.kind, request.payload)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return ExplanationResponse(**result.to_dict())

    @app.get("/healthz", response_model=HealthResponse)
    def healthz(response: Response) -> HealthResponse:
        report = repo.health()
        if report.get("status") != "ok":
            response.status_code = 503
        return HealthResponse(**report)

    @app.get("/api/signals", response_model=SignalsResponse)
    def get_signals(
        strategy_id: Annotated[int, Query(gt=0)],
        trade_date: Annotated[date | None, Query(alias="date")] = None,
    ) -> SignalsResponse:
        return SignalsResponse(**repo.signals(strategy_id, trade_date))

    @app.get("/api/signals/hit-tracking", response_model=HitTrackingResponse)
    def get_hit_tracking(
        strategy_id: Annotated[int, Query(gt=0)],
        start: Annotated[date | None, Query()] = None,
        end: Annotated[date | None, Query()] = None,
    ) -> HitTrackingResponse:
        return HitTrackingResponse(**repo.hit_tracking(strategy_id, start=start, end=end))

    @app.get("/api/confirm/{trade_date}", response_model=ConfirmResponse)
    def get_confirm(
        trade_date: date,
        strategy_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> ConfirmResponse:
        return ConfirmResponse(**repo.confirm(trade_date, strategy_id))

    @app.get("/api/factors", response_model=list[FactorSummary])
    def get_factors(
        category: Annotated[str | None, Query()] = None,
    ) -> list[FactorSummary]:
        return [FactorSummary(**item) for item in repo.factors(category=category)]

    @app.get("/api/factors/registry", response_model=FactorRegistryResponse)
    def get_factor_registry(
        category: Annotated[str | None, Query()] = None,
    ) -> FactorRegistryResponse:
        return FactorRegistryResponse(**repo.factor_registry(category=category))

    @app.get("/api/factors/{factor_id}/ic", response_model=FactorICResponse)
    def get_factor_ic(factor_id: str) -> FactorICResponse:
        return FactorICResponse(**repo.factor_ic(factor_id))

    @app.get("/api/factor-lifecycle", response_model=FactorLifecycleResponse)
    def get_factor_lifecycle(
        factor_name: Annotated[str | None, Query(max_length=64)] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
    ) -> FactorLifecycleResponse:
        return FactorLifecycleResponse(
            **repo.factor_lifecycle(factor_name=factor_name, limit=limit)
        )

    @app.get("/api/backtest/runs", response_model=BacktestRunsResponse)
    def get_backtest_runs(
        strategy_id: Annotated[int | None, Query(gt=0)] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
    ) -> BacktestRunsResponse:
        runs = repo.list_backtest_runs(strategy_id=strategy_id, limit=limit)
        return BacktestRunsResponse(runs=[BacktestRunSummary(**item) for item in runs])

    @app.post(
        "/api/backtest/run",
        response_model=BacktestSubmitResponse,
        status_code=202,
    )
    def submit_backtest(payload: BacktestRunRequest) -> BacktestSubmitResponse:
        overrides = payload.model_dump(exclude={"strategy_id"}, exclude_none=True)
        try:
            result = repo.submit_backtest(payload.strategy_id, overrides)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return BacktestSubmitResponse(**result)

    @app.get(
        "/api/backtest/{run_id}/report",
        response_model=BacktestReportResponse,
    )
    def get_backtest_report(run_id: int) -> BacktestReportResponse:
        return BacktestReportResponse(**repo.backtest_report(run_id))

    @app.get("/api/strategies", response_model=list[StrategySummary])
    def get_strategies(
        status: Annotated[str | None, Query()] = None,
    ) -> list[StrategySummary]:
        _check_status(status)
        return [StrategySummary(**item) for item in repo.list_strategies(status)]

    @app.post(
        "/api/strategies",
        response_model=SavedStrategyResponse,
        status_code=201,
        responses={422: {"model": ErrorResponse}},
    )
    def create_strategy(
        payload: _ConfigBody,
        status: Annotated[str, Query()] = "draft",
    ) -> SavedStrategyResponse:
        _check_status(status)
        _validate_config(payload)
        return SavedStrategyResponse(**repo.create_strategy(payload, status=status))

    @app.get("/api/strategies/{strategy_id}", response_model=StrategyDetail)
    def get_strategy(strategy_id: int) -> StrategyDetail:
        return StrategyDetail(**repo.get_strategy(strategy_id))

    @app.post(
        "/api/strategies/{strategy_id}/save",
        response_model=StrategyDetail,
        responses={422: {"model": ErrorResponse}},
    )
    def save_strategy(
        strategy_id: int,
        payload: _ConfigBody,
        status: Annotated[str | None, Query()] = None,
    ) -> StrategyDetail:
        _check_status(status)
        _validate_config(payload)
        return StrategyDetail(**repo.save_strategy(strategy_id, payload, status=status))

    @app.post(
        "/api/strategies/{strategy_id}/clone",
        response_model=SavedStrategyResponse,
        status_code=201,
    )
    def clone_strategy(strategy_id: int, payload: CloneRequest) -> SavedStrategyResponse:
        _check_status(payload.status)
        cloned = repo.clone_strategy(strategy_id, payload.name, status=payload.status)
        return SavedStrategyResponse(**cloned)

    @app.get("/api/replay/{trade_date}", response_model=ReplayResponse)
    def get_replay(trade_date: date) -> ReplayResponse:
        return ReplayResponse(**repo.replay(trade_date))

    @app.get(
        "/api/replay/{trade_date}/limit-up",
        response_model=LimitUpReviewResponse,
    )
    def get_limit_up_review(trade_date: date) -> LimitUpReviewResponse:
        return LimitUpReviewResponse(**repo.limit_up_review(trade_date))

    @app.get(
        "/api/replay/{trade_date}/top-traders",
        response_model=TopTradersReviewResponse,
    )
    def get_top_traders_review(trade_date: date) -> TopTradersReviewResponse:
        return TopTradersReviewResponse(**repo.top_traders_review(trade_date))

    @app.get(
        "/api/replay/{trade_date}/volume",
        response_model=VolumeReviewResponse,
    )
    def get_volume_review(trade_date: date) -> VolumeReviewResponse:
        return VolumeReviewResponse(**repo.volume_review(trade_date))

    @app.get(
        "/api/replay/{trade_date}/sentiment",
        response_model=SentimentReviewResponse,
    )
    def get_sentiment_review(trade_date: date) -> SentimentReviewResponse:
        return SentimentReviewResponse(**repo.sentiment_review(trade_date))

    @app.get("/api/market/{trade_date}", response_model=MarketOverviewResponse)
    def get_market_overview(trade_date: date) -> MarketOverviewResponse:
        return MarketOverviewResponse(**repo.market_overview(trade_date))

    @app.get("/api/tca/summary", response_model=TcaSummaryResponse)
    def get_tca_summary(
        start: Annotated[date | None, Query()] = None,
        end: Annotated[date | None, Query()] = None,
        source: Annotated[str | None, Query()] = None,
        period: Annotated[str, Query()] = "daily",
    ) -> TcaSummaryResponse:
        if source is not None and source not in TCA_SOURCES:
            raise HTTPException(
                status_code=422,
                detail=f"未知来源 {source!r}，可选：{list(TCA_SOURCES)}",
            )
        if period not in PERIODS:
            raise HTTPException(
                status_code=422,
                detail=f"未知聚合周期 {period!r}，可选：{list(PERIODS)}",
            )
        if start is not None and end is not None and start > end:
            raise HTTPException(status_code=422, detail="起始日晚于结束日")
        try:
            payload = repo.tca_summary(start, end, source, period)
        except TcaError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return TcaSummaryResponse(**payload)

    @app.get(
        "/api/reports/decision/history",
        response_model=list[DecisionHistoryItem],
    )
    def get_decision_history(
        limit: Annotated[int, Query(ge=1, le=120)] = 30,
    ) -> list[DecisionHistoryItem]:
        return [DecisionHistoryItem(**item) for item in repo.decision_history(limit)]

    @app.get(
        "/api/reports/decision/{trade_date}",
        response_model=DecisionReportResponse,
    )
    def get_decision(trade_date: date) -> DecisionReportResponse:
        return DecisionReportResponse(**repo.decision(trade_date))

    @app.get("/api/news", response_model=NewsListResponse)
    def get_news(
        symbol: Annotated[str | None, Query()] = None,
        since: Annotated[datetime | None, Query()] = None,
        until: Annotated[datetime | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> NewsListResponse:
        if since is not None and until is not None and since > until:
            raise HTTPException(status_code=422, detail="起始时间晚于结束时间")
        return NewsListResponse(**repo.news(symbol, since, until, limit))

    # ---- 工作台：运行监控（票 63；仅本机使用，无鉴权）----

    @app.post("/api/pipeline/runs", response_model=PipelineRunStarted, status_code=202)
    def start_pipeline_run(request: PipelineRunStartRequest) -> PipelineRunStarted:
        if run_service is None:
            raise HTTPException(status_code=503, detail="运行服务未初始化")
        try:
            payload = run_service.start(
                request.trade_date,
                mode=request.mode,
                force=request.force,
            )
        except NonTradingDay as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RunInProgress as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PipelineStartError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return PipelineRunStarted(**payload)

    @app.get("/api/pipeline/runs", response_model=list[PipelineRunSummary])
    def list_pipeline_runs(
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> list[PipelineRunSummary]:
        return [PipelineRunSummary(**item) for item in repo.pipeline_runs(limit)]

    @app.get("/api/pipeline/runs/{run_id}", response_model=PipelineRunDetail)
    def get_pipeline_run(run_id: int) -> PipelineRunDetail:
        return PipelineRunDetail(**repo.pipeline_run(run_id))

    @app.post("/api/pipeline/runs/{run_id}/abandon", response_model=PipelineRunSummary)
    def abandon_pipeline_run(run_id: int) -> PipelineRunSummary:
        return PipelineRunSummary(**repo.abandon_pipeline_run(run_id))

    # ---- 工作台：代码补全（票 63）----

    @app.get("/api/symbols/search", response_model=list[SymbolSearchHit])
    def search_symbols(
        q: Annotated[str, Query()] = "",
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        board: Annotated[str | None, Query()] = None,
    ) -> list[SymbolSearchHit]:
        if not q.strip():
            raise HTTPException(status_code=400, detail="q 不能为空")
        return [
            SymbolSearchHit(**item) for item in repo.search_symbols(q, limit=limit, board=board)
        ]

    # ---- 自选股（票 66；只读聚合 + 单实例偏好表）----

    @app.get("/api/watchlist", response_model=WatchlistResponse)
    def get_watchlist(
        trade_date: Annotated[date | None, Query()] = None,
    ) -> WatchlistResponse:
        return WatchlistResponse(**repo.watchlist(trade_date))

    @app.post("/api/watchlist", response_model=WatchlistAddResponse)
    def add_watchlist(request: WatchlistAddRequest) -> WatchlistAddResponse:
        try:
            return WatchlistAddResponse(**repo.watchlist_add(request.symbol, request.note))
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/watchlist/{symbol}")
    def remove_watchlist(symbol: str) -> dict[str, Any]:
        try:
            return repo.watchlist_remove(symbol)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/watchlist/import", response_model=WatchlistImportResponse)
    def import_watchlist(request: WatchlistImportRequest) -> WatchlistImportResponse:
        try:
            return WatchlistImportResponse(**repo.watchlist_import(request.text))
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ---- 工作台：报告索引（票 63；须在 /api/reports/{kind} 之前注册）----

    @app.get("/api/reports/index", response_model=list[ReportIndexItem])
    def get_reports_index(
        limit: Annotated[int, Query(ge=1, le=60)] = 12,
    ) -> list[ReportIndexItem]:
        return [ReportIndexItem(**item) for item in repo.reports_index(limit)]

    # ---- LLM 主导分析（票 64；展示/复盘层，无鉴权）----

    @app.get("/api/llm/analysis/{trade_date}")
    def get_llm_analyses(trade_date: date) -> list[dict[str, Any]]:
        return repo.llm_analyses(trade_date)

    @app.get("/api/llm/analysis/{trade_date}/{symbol}")
    def get_llm_analysis(trade_date: date, symbol: str) -> dict[str, Any]:
        return repo.llm_analysis(trade_date, symbol)

    @app.get("/api/llm/analyses/{analysis_id}/checks")
    def get_llm_analysis_checks(analysis_id: int) -> dict[str, Any]:
        return repo.llm_analysis_checks(analysis_id)

    # ---- Agent 策略问股（票 65；只读工具 + 预算护栏，默认关闭）----

    def _agent() -> Agent:
        if agent is None or not agent.available:
            raise HTTPException(status_code=503, detail="agent_disabled")
        return agent

    @app.post("/api/agent/chat")
    def agent_chat(request: AgentChatRequest) -> dict[str, Any]:
        bot = _agent()
        try:
            return bot.chat(request.message, session_id=request.session_id)
        except AgentNotFound as exc:
            raise HTTPException(status_code=404, detail=f"会话不存在：{exc}") from exc
        except AgentClosed as exc:
            raise HTTPException(status_code=409, detail="会话已关闭，请新建会话") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/agent/sessions")
    def agent_sessions(limit: int = Query(20, ge=1, le=100)) -> list[dict[str, Any]]:
        return _agent().list_sessions(limit)

    @app.get("/api/agent/sessions/{session_id}")
    def agent_session(session_id: str) -> dict[str, Any]:
        try:
            return _agent().session(session_id)
        except AgentNotFound as exc:
            raise HTTPException(status_code=404, detail=f"会话不存在：{exc}") from exc

    @app.delete("/api/agent/sessions/{session_id}")
    def close_agent_session(session_id: str) -> dict[str, Any]:
        try:
            return _agent().close_session(session_id)
        except AgentNotFound as exc:
            raise HTTPException(status_code=404, detail=f"会话不存在：{exc}") from exc

    @app.get(
        "/api/reports/{kind}",
        responses={200: {"content": {"application/pdf": {}}}},
    )
    def get_report(
        kind: str,
        trade_date: Annotated[date | None, Query(alias="date")] = None,
    ) -> Response:
        if kind not in REPORT_KINDS:
            raise HTTPException(
                status_code=404,
                detail=f"未知报表类型 {kind!r}，可选：{list(REPORT_KINDS)}",
            )
        try:
            payload = repo.report(kind, trade_date)
            pdf = render_report_pdf(payload)
        except ReportError as exc:
            raise HTTPException(
                status_code=500,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 对外返回结构化错误
            logger.exception("报表生成失败：{}", kind)
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "report_render_failed",
                    "message": f"{type(exc).__name__}: {exc}",
                },
            ) from exc
        filename = f"{payload['kind']}-{payload['period']['end']}.pdf"
        return Response(
            content=pdf,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/lineage/{strategy_id}", response_model=LineageResponse)
    def get_lineage(strategy_id: int) -> LineageResponse:
        return LineageResponse(**repo.lineage(strategy_id))

    @app.post("/api/replay", response_model=LineageReplayResponse)
    def post_replay(payload: LineageReplayRequest) -> LineageReplayResponse:
        return LineageReplayResponse(
            **repo.replay_lineage(payload.strategy_id, payload.data_snapshot_date)
        )

    @app.get("/api/corrections", response_model=CorrectionsResponse)
    def get_corrections(
        factor_name: Annotated[str | None, Query()] = None,
        start: Annotated[date | None, Query()] = None,
        end: Annotated[date | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> CorrectionsResponse:
        return CorrectionsResponse(corrections=repo.corrections(factor_name, start, end, limit))


def _validate_config(payload: Mapping[str, Any]) -> None:
    errors = validate_strategy_config(payload)
    if errors:
        raise HTTPException(status_code=422, detail=errors)


def _check_status(status: str | None) -> None:
    if status is not None and status not in VALID_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"非法策略状态 {status!r}，可选：{list(VALID_STATUSES)}",
        )


def _mount_frontend(app: FastAPI, static_dir: Path | str | None) -> None:
    dist = Path(static_dir) if static_dir is not None else DEFAULT_STATIC_DIR
    if not (dist / "index.html").exists():
        return
    app.mount("/", _SPAStaticFiles(directory=str(dist), html=True), name="frontend")


class _SPAStaticFiles(StaticFiles):
    """静态资源 + History 路由回退（非 API 的无扩展名路径返回 index.html）。"""

    async def get_response(self, path: str, scope: Any) -> Response:
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404 or not self._is_spa_path(path):
                raise
            return await super().get_response("index.html", scope)
        if response.status_code == 404 and self._is_spa_path(path):
            return await super().get_response("index.html", scope)
        return response

    @staticmethod
    def _is_spa_path(path: str) -> bool:
        normalized = path.lstrip("/")
        return not normalized.startswith("api/") and "." not in Path(normalized).name
