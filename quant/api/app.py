"""FastAPI 应用：选股/因子/回测/策略/复盘端点（详细设计 §10.1）。

仅本地使用：由 scripts/run_api.py 固定监听 127.0.0.1，无鉴权。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import Body, FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.websockets import WebSocketDisconnect
from psycopg import Connection
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from quant.agent.loop import Agent, AgentClosed, AgentNotFound
from quant.api.auth import (
    SESSION_COOKIE,
    AuthStore,
    PgAuthStore,
    session_digest,
)
from quant.api.repository import (
    Conflict,
    NotFound,
    PgRepository,
    Repository,
    RepositoryError,
)
from quant.api.schemas import (
    AgentChatRequest,
    AlertItem,
    AlertListResponse,
    AlertReadResponse,
    AlertRuleItem,
    AlertRulesRunResponse,
    AlertRuleUpdate,
    AlertSubscriptionsResponse,
    AlertSubscriptionUpdate,
    BacktestBatchCreateRequest,
    BacktestDefinitionCreateRequest,
    BacktestReportResponse,
    BacktestRunRequest,
    BacktestRunsResponse,
    BacktestRunSummary,
    BacktestSubmitResponse,
    CloneRequest,
    ConfirmResponse,
    CorrectionsResponse,
    DailyBriefResponse,
    DataQualityResponse,
    DecisionHistoryItem,
    DecisionReportResponse,
    ErrorResponse,
    ExplainRequest,
    ExplanationResponse,
    FactorCreateRequest,
    FactorICResponse,
    FactorLifecycleResponse,
    FactorRegistryResponse,
    FactorSummary,
    FactorUpdateRequest,
    HealthResponse,
    HitTrackingResponse,
    KlineDrawingsRequest,
    KlineDrawingsResponse,
    KlineTrainingActionRequest,
    KlineTrainingBarPage,
    KlineTrainingCareerResponse,
    KlineTrainingChipDistribution,
    KlineTrainingCreateRequest,
    KlineTrainingFinishRequest,
    KlineTrainingSessionResponse,
    KlineTrainingSessionSummary,
    LimitUpReviewResponse,
    LineageReplayRequest,
    LineageReplayResponse,
    LineageResponse,
    MarketOverviewResponse,
    MarketVolumeResponse,
    NewsListResponse,
    NotifyChannelInfo,
    NotifyChannelsResponse,
    NotifyTestRequest,
    NotifyTestResponse,
    PaperPortfolioDetail,
    PaperPortfolioSummary,
    PaperRebuildResponse,
    PaperTradeItem,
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
    StrategyHealthEvaluateResponse,
    StrategyHealthItem,
    StrategyLibraryResponse,
    StrategyParamSpec,
    StrategyStatusRequest,
    StrategySummary,
    SymbolSearchHit,
    TaskBatchResponse,
    TaskCreateRequest,
    TaskDefinitionBatchResponse,
    TaskDefinitionCreateRequest,
    TaskDefinitionMutationResponse,
    TaskDefinitionResponse,
    TaskDefinitionRunRequest,
    TaskDefinitionUpdateRequest,
    TaskLogResponse,
    TaskRunResponse,
    TaskWorkItemResponse,
    TcaSummaryResponse,
    TopTradersReviewResponse,
    VolumeReviewResponse,
    WalkForwardRun,
    WatchlistAddRequest,
    WatchlistAddResponse,
    WatchlistGroupDeleteRequest,
    WatchlistGroupRequest,
    WatchlistImportRequest,
    WatchlistImportResponse,
    WatchlistPreviewRequest,
    WatchlistResponse,
)
from quant.data.boards import STEPS as BOARD_STEPS
from quant.data.calendar import latest_trade_date as calendar_latest_trade_date
from quant.data.ingestion.base import install_network_timeouts
from quant.factor.backfill import execute_factor_backfill
from quant.factor.indicators import parse_ma_windows
from quant.intraday.confirm import RealtimeSource, build_realtime_source
from quant.intraday.stream import RealtimeHub
from quant.kline_training import TrainingPeriod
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
from quant.stock_detail import StockNotFoundError
from quant.strategy.config import StrategyConfigError, validate_strategy_config
from quant.strategy.feasibility import ThresholdInfeasible
from quant.strategy.store import VALID_STATUSES
from quant.tasks.anchor import execute_anchor, normalize_anchor_params
from quant.tasks.boards import execute_board_refresh, normalize_board_params
from quant.tasks.definitions import PERIODIC_SCHEDULES, TaskDefinitionService
from quant.tasks.dispatcher import TaskDispatcher
from quant.tasks.index_refresh import execute_index_refresh, normalize_index_params
from quant.tasks.ingest import execute_daily_ingest, normalize_ingest_params
from quant.tasks.replay import execute_replay_ingest, normalize_replay_params
from quant.tasks.service import TaskConflict, TaskNotFound, TaskService
from quant.tasks.social_ingest import execute_social_ingest, normalize_social_params
from quant.tasks.social_watch import execute_social_watch, normalize_social_watch_params
from quant.tasks.walk_forward import execute_walk_forward, normalize_walk_forward_params
from quant.tca import PERIODS, TCA_SOURCES, TcaError

API_HOST = "127.0.0.1"
DEFAULT_STATIC_DIR = Path("web/dist")
logger = logging.getLogger(__name__)

_ConfigBody = Annotated[dict[str, Any], Body(description="完整策略配置 JSON")]


def _parse_ma_query(value: str | None) -> tuple[int, ...] | None:
    try:
        return parse_ma_windows(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _repository_data_dir(repository: Any) -> Any:
    """读取仓储数据目录，不触发 FakeRepository 的防御性 __getattr__。"""
    instance_vars = getattr(repository, "__dict__", None)
    if isinstance(instance_vars, dict) and "data_dir" in instance_vars:
        return instance_vars["data_dir"]
    if "data_dir" in vars(type(repository)):
        return repository.data_dir
    return None


def _repository_task_service(repository: Any) -> TaskService | None:
    """读取真实仓储的任务服务，避开 FakeRepository 的防御性 __getattr__。"""
    instance_vars = getattr(repository, "__dict__", None)
    if isinstance(instance_vars, dict):
        service = instance_vars.get("task_service")
        if service is not None:
            return cast(TaskService, service)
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
    realtime_source: RealtimeSource | None = None,
    realtime_hub: RealtimeHub | None = None,
    auth_required: bool | None = None,
    auth_store: AuthStore | None = None,
) -> FastAPI:
    """构造应用；测试注入 FakeRepository，生产默认 PgRepository。"""
    repository = repo if repo is not None else PgRepository(data_dir=data_dir)
    if auth_required is None:
        # 默认构造（repo=None）即生产；测试一律显式注入仓储，自动关闭鉴权。
        disabled = os.environ.get("QUANT_AUTH_DISABLED", "").strip().lower()
        auth_required = repo is None and disabled not in {"1", "true", "yes"}
    if auth_required and auth_store is None:
        auth_store = PgAuthStore()
    task_service = _repository_task_service(repository)
    cache_root = Path(_repository_data_dir(repository) or data_dir or "data") / "llm_cache"
    explainer_instance = explainer or Explainer(cache_dir=cache_root)
    service = run_service or PipelineRunService(
        data_dir=_repository_data_dir(repository) or data_dir,
        task_service=task_service,
    )
    if task_service is not None and service.task_service is None:
        service.task_service = task_service
    agent_instance = agent or Agent(data_dir=_repository_data_dir(repository) or data_dir or "data")
    if realtime_hub is None:
        if realtime_source is None:
            from quant.core.config import get_settings

            realtime_source = build_realtime_source(get_settings())
        realtime_hub = RealtimeHub(realtime_source)

    dispatcher: TaskDispatcher | None = None
    definition_service: TaskDefinitionService | None = None
    repository_vars = getattr(repository, "__dict__", {})
    connector = repository_vars.get("_connect") if isinstance(repository_vars, dict) else None
    if task_service is not None and callable(connector):
        connect_fn = cast(Callable[[], Connection], connector)
        definition_service = TaskDefinitionService(task_service, connect_fn=connect_fn)

        def run_backtest_task(task: dict[str, Any]) -> None:
            params = dict(task["params"])
            owner = params.pop("owner", None)
            request = BacktestRunRequest.model_validate(params)
            overrides = request.model_dump(exclude={"strategy_id"}, exclude_none=True)
            overrides.pop("confirm", None)
            # 定义里存的是创建时的版本 id；执行时解析到当前 active 版本，
            # 避免策略更新后定时回测一直跑旧版本。
            strategy_id = request.strategy_id
            if request.cost_source_run_id is None:
                strategy_id = cast(Any, repository).resolve_strategy_version(strategy_id, owner)
            cast(Any, repository).submit_backtest(
                strategy_id,
                overrides,
                existing_task_id=int(task["task_id"]),
                owner_id=owner,
            )

        from quant.core.config import get_settings
        from quant.research_ai.worker import execute_research_trial, reap_stale_tasks

        research_trial_timeout = get_settings().research_trial_timeout_seconds

        def run_research_trial_task(task: dict[str, Any]) -> None:
            if not get_settings().research_ai_enabled:
                task_service.fail(int(task["task_id"]), "RESEARCH_DISABLED", {})
                return
            execute_research_trial(
                task_service=task_service,
                task_id=int(task["task_id"]),
                connect_fn=connect_fn,
                data_dir=Path(_repository_data_dir(repository) or data_dir or "data"),
                params=task["params"],
                timeout_seconds=research_trial_timeout,
            )

        def run_pipeline_task(task: dict[str, Any]) -> None:
            request = PipelineRunStartRequest.model_validate(task["params"])
            task_id = int(task["task_id"])
            try:
                service.start(
                    request.trade_date,
                    mode=request.mode,
                    force=request.force,
                    fund_flow_backfill_days=request.fund_flow_backfill_days,
                    existing_task_id=task_id,
                )
            except RunInProgress as exc:
                # 已有日终运行持锁时让出执行权，稍后重试，避免任务被判失败
                task_service.requeue_later(
                    task_id,
                    delay_seconds=120,
                    message=f"已有日终运行在执行，{exc}；120 秒后自动重试",
                )

        dispatcher = TaskDispatcher(
            task_service,
            {
                "daily_ingest": lambda task: execute_daily_ingest(
                    task_service=task_service,
                    task_id=int(task["task_id"]),
                    connect_fn=connect_fn,
                    data_dir=Path(_repository_data_dir(repository) or data_dir or "data"),
                    params=task["params"],
                ),
                "replay_ingest": lambda task: execute_replay_ingest(
                    task_service=task_service,
                    task_id=int(task["task_id"]),
                    connect_fn=connect_fn,
                    params=task["params"],
                ),
                "strategy_backtest": run_backtest_task,
                "daily_pipeline": run_pipeline_task,
                "board_refresh": lambda task: execute_board_refresh(
                    task_service=task_service,
                    task_id=int(task["task_id"]),
                    connect_fn=connect_fn,
                    params=task["params"],
                ),
                "anchor_check": lambda task: execute_anchor(
                    task_service=task_service,
                    task_id=int(task["task_id"]),
                    connect_fn=connect_fn,
                    data_dir=Path(_repository_data_dir(repository) or data_dir or "data"),
                    params=task["params"],
                ),
                "index_refresh": lambda task: execute_index_refresh(
                    task_service=task_service,
                    task_id=int(task["task_id"]),
                    data_dir=Path(_repository_data_dir(repository) or data_dir or "data"),
                    params=task["params"],
                ),
                "social_ingest": lambda task: execute_social_ingest(
                    task_service=task_service,
                    task_id=int(task["task_id"]),
                    connect_fn=connect_fn,
                    params=task["params"],
                ),
                "social_watch": lambda task: execute_social_watch(
                    task_service=task_service,
                    task_id=int(task["task_id"]),
                    connect_fn=connect_fn,
                    params=task["params"],
                ),
                "walk_forward": lambda task: execute_walk_forward(
                    task_service=task_service,
                    task_id=int(task["task_id"]),
                    connect_fn=connect_fn,
                    data_dir=Path(_repository_data_dir(repository) or data_dir or "data"),
                    params=task["params"],
                ),
                "ai_research_trial": run_research_trial_task,
                "factor_backfill": lambda task: execute_factor_backfill(
                    task_service=task_service,
                    task_id=int(task["task_id"]),
                    connect_fn=connect_fn,
                    data_dir=Path(_repository_data_dir(repository) or data_dir or "data"),
                    params=task["params"],
                ),
            },
            definition_service=definition_service,
            concurrency={
                "ai_research_trial": get_settings().research_trial_concurrency,
            },
            stale_reaper=lambda: reap_stale_tasks(
                connect_fn=connect_fn,
                timeout_seconds=research_trial_timeout,
            ),
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        install_network_timeouts()
        if callable(getattr(type(repository), "recover_interrupted_backtests", None)):
            try:
                recovered = cast(Any, repository).recover_interrupted_backtests()
                if recovered:
                    logger.warning("服务重启：%d 个未完成回测运行记录已收口", recovered)
            except Exception:  # noqa: BLE001 - 恢复失败不阻塞启动
                logger.exception("恢复中断回测失败")
        if callable(getattr(type(repository), "recover_interrupted_pipeline_runs", None)):
            try:
                recovered = cast(Any, repository).recover_interrupted_pipeline_runs()
                if recovered:
                    logger.warning("服务重启：%d 个已取消日终运行记录已收口", recovered)
            except Exception:  # noqa: BLE001 - 恢复失败不阻塞启动
                logger.exception("恢复中断日终运行记录失败")
        if task_service is not None:
            try:
                recovered_tasks = task_service.recover_interrupted()
                if recovered_tasks["requeued"] or recovered_tasks["cancelled"]:
                    logger.warning("服务重启任务恢复：%s", recovered_tasks)
            except Exception:  # noqa: BLE001 - 恢复失败不阻塞启动
                logger.exception("恢复中断任务失败")
        if dispatcher is not None:
            dispatcher.start()
        await realtime_hub.start()
        research_stop = None
        if (
            dispatcher is not None
            and get_settings().research_ai_enabled
            and get_settings().research_model_enabled
        ):
            from quant.research_ai.agent import start_loop

            research_stop = start_loop(connect_fn, task_service)
        try:
            yield
        finally:
            if research_stop is not None:
                research_stop.set()
            if dispatcher is not None:
                dispatcher.stop()
            await realtime_hub.stop()

    app = FastAPI(
        title="quant-ant API",
        version="0.1.0",
        description="个人 A 股量化研究：榜单 / 因子 / 回测 / 策略 / 复盘",
        lifespan=lifespan,
    )

    _register_error_handlers(app)
    app.state.auth_store = auth_store
    app.state.auth_required = bool(auth_required)
    _register_routes(
        app,
        repository,
        explainer_instance,
        realtime_hub,
        notify_router,
        service,
        agent_instance,
        task_service,
        dispatcher,
        definition_service=definition_service,
        queue_pipeline_requests=run_service is None,
        auth_required=bool(auth_required),
        auth_store=auth_store,
    )
    from quant.api.routers.admin import router as admin_router
    from quant.api.routers.auth import router as auth_router
    from quant.api.routers.lab import router as lab_router
    from quant.api.routers.llm_review import router as llm_review_router
    from quant.api.routers.research import router as research_router
    from quant.api.routers.social import router as social_router

    app.include_router(auth_router, prefix="/api")
    app.include_router(admin_router)
    app.include_router(social_router)
    app.include_router(research_router)
    app.include_router(lab_router)
    app.include_router(llm_review_router)
    _register_auth_middleware(app, auth_store, bool(auth_required))
    _mount_frontend(app, static_dir)
    return app


AUTH_EXEMPT_PATHS = frozenset(
    {
        "/healthz",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/status",
        "/api/auth/bootstrap",
    }
)
# 菜单与 API 前缀的对应关系：默认角色没有任务管理菜单，请求也要一并拒绝。
MENU_API_PREFIXES: tuple[tuple[str, str], ...] = (
    ("/api/tasks", "tasks.tasks"),
    ("/api/task-definitions", "tasks.workbench"),
    ("/api/data/quality", "tasks.data-quality"),
    ("/api/alerts", "tasks.alerts"),
)


def _register_auth_middleware(
    app: FastAPI,
    store: AuthStore | None,
    required: bool,
) -> None:
    if not required or store is None:
        return

    @app.middleware("http")
    async def auth_gate(request: Request, call_next: Any) -> Response:
        path = request.url.path
        if path in AUTH_EXEMPT_PATHS or not path.startswith("/api/"):
            return await call_next(request)
        token = request.cookies.get(SESSION_COOKIE)
        user = await run_in_threadpool(store.session_user, session_digest(token)) if token else None
        if user is None:
            return JSONResponse(status_code=401, content={"detail": "未登录或会话已过期"})
        request.state.user = user
        if user.get("must_change_password") and not path.startswith("/api/auth/"):
            return JSONResponse(
                status_code=403,
                content={"detail": "请先修改初始密码"},
            )
        if not user.get("is_super"):
            for prefix, code in MENU_API_PREFIXES:
                if path.startswith(prefix):
                    codes = await run_in_threadpool(
                        store.menu_codes,
                        int(user["user_id"]),
                        False,
                    )
                    if code not in codes:
                        return JSONResponse(status_code=403, content={"detail": "无此菜单权限"})
                    break
        return await call_next(request)


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RepositoryError)
    async def _repository_error(_: Request, exc: RepositoryError) -> JSONResponse:
        status = 404 if isinstance(exc, NotFound) else 409 if isinstance(exc, Conflict) else 400
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    @app.exception_handler(TaskNotFound)
    async def _task_not_found(_: Request, exc: TaskNotFound) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(TaskConflict)
    async def _task_conflict(_: Request, exc: TaskConflict) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(StockNotFoundError)
    async def _stock_not_found(_: Request, exc: StockNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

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
    realtime_hub: RealtimeHub,
    notify_router: NotifyRouter | None = None,
    run_service: PipelineRunService | None = None,
    agent: Agent | None = None,
    task_service: TaskService | None = None,
    dispatcher: TaskDispatcher | None = None,
    definition_service: TaskDefinitionService | None = None,
    queue_pipeline_requests: bool = True,
    auth_required: bool = False,
    auth_store: AuthStore | None = None,
) -> None:
    def _tasks() -> TaskService:
        if task_service is None:
            raise HTTPException(status_code=503, detail="统一任务服务未初始化")
        return task_service

    def _definitions() -> TaskDefinitionService:
        if definition_service is None:
            raise HTTPException(status_code=503, detail="任务配置服务未初始化")
        return definition_service

    def _router() -> NotifyRouter:
        if notify_router is not None:
            return notify_router
        from quant.core.config import get_settings

        return build_router(get_settings())

    def _owner(request: Request) -> int | None:
        """数据归属过滤：未登录/超管/系统返回 None（不过滤），普通用户返回 user_id。"""
        user = getattr(request.state, "user", None)
        if not user or user.get("is_super"):
            return None
        return int(user["user_id"])

    def _personal_key(request: Request) -> str:
        """个人账户键（K 线训练等）：始终用当前用户，超管也不例外。"""
        user = getattr(request.state, "user", None)
        if not user or int(user.get("user_id") or 0) == 0:
            return "local"
        return str(int(user["user_id"]))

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
        request: Request,
        strategy_id: Annotated[int | None, Query(gt=0)] = None,
        trade_date: Annotated[date | None, Query(alias="date")] = None,
    ) -> SignalsResponse:
        return SignalsResponse(**repo.signals(strategy_id, trade_date, owner_id=_owner(request)))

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

    @app.get("/api/industries", response_model=list[str])
    def get_industries() -> list[str]:
        return repo.list_industries()

    @app.get("/api/factors", response_model=list[FactorSummary])
    def get_factors(
        category: Annotated[str | None, Query()] = None,
        q: Annotated[str | None, Query()] = None,
        origin: Annotated[Literal["manual", "system", "ai"] | None, Query()] = None,
    ) -> list[FactorSummary]:
        search = q.strip() if q is not None else None
        if origin is None:
            items = repo.factors(category=category, q=search or None)
        else:
            items = repo.factors(category=category, q=search or None, origin=origin)
        return [FactorSummary(**item) for item in items]

    @app.post("/api/factors", response_model=FactorSummary, status_code=201)
    def create_factor(request: FactorCreateRequest) -> FactorSummary:
        try:
            return FactorSummary(**repo.create_factor(request.model_dump()))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.patch("/api/factors/{factor_id}", response_model=FactorSummary)
    def update_factor(factor_id: int, request: FactorUpdateRequest) -> FactorSummary:
        try:
            return FactorSummary(
                **repo.update_factor(factor_id, request.model_dump(exclude_unset=True))
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.delete("/api/factors/{factor_id}", status_code=204)
    def delete_factor(factor_id: int) -> Response:
        repo.delete_factor(factor_id)
        return Response(status_code=204)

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
        request: Request,
        strategy_id: Annotated[int | None, Query(gt=0)] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
    ) -> BacktestRunsResponse:
        runs = repo.list_backtest_runs(
            strategy_id=strategy_id,
            limit=limit,
            owner_id=_owner(request),
        )
        return BacktestRunsResponse(runs=[BacktestRunSummary(**item) for item in runs])

    @app.post(
        "/api/backtest/run",
        response_model=BacktestSubmitResponse,
        response_model_exclude_none=True,
        status_code=202,
    )
    def submit_backtest(request: Request, payload: BacktestRunRequest) -> BacktestSubmitResponse:
        if task_service is not None:
            task_params = payload.model_dump(exclude_none=True)
            task, _ = _create_task("strategy_backtest", task_params, task_owner_id=_owner(request))
            return BacktestSubmitResponse(status=task["status"], task_id=task["task_id"])
        # 无任务表的测试/兼容仓储保留原直接提交行为；生产环境统一走队列。
        overrides = payload.model_dump(exclude={"strategy_id"}, exclude_none=True)
        if not overrides.get("all_market"):
            overrides.pop("all_market", None)
        if not overrides.get("confirm"):
            overrides.pop("confirm", None)
        try:
            result = repo.submit_backtest(
                payload.strategy_id,
                overrides,
                owner_id=_owner(request),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return BacktestSubmitResponse(**result)

    @app.get(
        "/api/backtest/{run_id}/report",
        response_model=BacktestReportResponse,
    )
    def get_backtest_report(request: Request, run_id: int) -> BacktestReportResponse:
        return BacktestReportResponse(**repo.backtest_report(run_id, owner_id=_owner(request)))

    @app.get("/api/strategies", response_model=list[StrategySummary])
    def get_strategies(
        request: Request,
        status: Annotated[str | None, Query()] = None,
        origin: Annotated[Literal["factory", "manual", "ai"] | None, Query()] = None,
        last_editor: Annotated[Literal["manual", "ai", "system"] | None, Query()] = None,
        has_ai_factor: Annotated[bool | None, Query()] = None,
    ) -> list[StrategySummary]:
        _check_status(status)
        filters: dict[str, Any] = {}
        if origin is not None:
            filters["origin"] = origin
        if last_editor is not None:
            filters["last_editor"] = last_editor
        if has_ai_factor is not None:
            filters["has_ai_factor"] = has_ai_factor
        return [
            StrategySummary(**item)
            for item in repo.list_strategies(
                status,
                owner_id=_owner(request),
                **filters,
            )
        ]

    @app.get("/api/strategy-templates")
    def strategy_templates() -> list[dict]:
        from quant.strategy.templates import templates

        return templates(_known_factor_names(repo))

    @app.get("/api/strategy-library", response_model=StrategyLibraryResponse)
    def get_strategy_library() -> StrategyLibraryResponse:
        return StrategyLibraryResponse(**repo.strategy_library())

    @app.get("/api/strategy/params", response_model=list[StrategyParamSpec])
    def get_strategy_params() -> list[StrategyParamSpec]:
        from quant.strategy.params import param_specs

        return [StrategyParamSpec(**item) for item in param_specs()]

    @app.post(
        "/api/strategies",
        response_model=SavedStrategyResponse,
        status_code=201,
        responses={422: {"model": ErrorResponse}},
    )
    def create_strategy(
        request: Request,
        payload: _ConfigBody,
        status: Annotated[str, Query()] = "draft",
    ) -> SavedStrategyResponse:
        _check_status(status)
        _validate_config(payload, _known_factor_names(repo))
        user = getattr(request.state, "user", None) or {}
        owner_id = int(user["user_id"]) if user else None
        return SavedStrategyResponse(
            **repo.create_strategy(payload, status=status, owner_id=owner_id)
        )

    @app.get("/api/strategies/{strategy_id}", response_model=StrategyDetail)
    def get_strategy(request: Request, strategy_id: int) -> StrategyDetail:
        return StrategyDetail(**repo.get_strategy(strategy_id, owner_id=_owner(request)))

    @app.post(
        "/api/strategies/{strategy_id}/save",
        response_model=StrategyDetail,
        responses={422: {"model": ErrorResponse}},
    )
    def save_strategy(
        request: Request,
        strategy_id: int,
        payload: _ConfigBody,
        status: Annotated[str | None, Query()] = None,
    ) -> StrategyDetail:
        _check_status(status)
        _validate_config(payload, _known_factor_names(repo))
        return StrategyDetail(
            **repo.save_strategy(strategy_id, payload, status=status, owner_id=_owner(request))
        )

    @app.post(
        "/api/strategies/{strategy_id}/clone",
        response_model=SavedStrategyResponse,
        status_code=201,
    )
    def clone_strategy(
        request: Request,
        strategy_id: int,
        payload: CloneRequest,
    ) -> SavedStrategyResponse:
        _check_status(payload.status)
        cloned = repo.clone_strategy(
            strategy_id,
            payload.name,
            status=payload.status,
            owner_id=_owner(request),
        )
        return SavedStrategyResponse(**cloned)

    @app.patch("/api/strategies/{strategy_id}/status", response_model=StrategyDetail)
    def update_strategy_status(
        request: Request,
        strategy_id: int,
        payload: StrategyStatusRequest,
    ) -> StrategyDetail:
        return StrategyDetail(
            **repo.update_strategy_status(strategy_id, payload.status, owner_id=_owner(request))
        )

    @app.delete("/api/strategies/{strategy_id}", status_code=204, response_class=Response)
    def delete_strategy(request: Request, strategy_id: int) -> Response:
        repo.delete_strategy(strategy_id, owner_id=_owner(request))
        return Response(status_code=204)

    @app.get("/api/calendar/latest-trade-date")
    def get_calendar_latest_trade_date(
        on_or_before: Annotated[date | None, Query()] = None,
    ) -> dict[str, str]:
        connect_fn: Callable[[], Connection] | None = getattr(repo, "_connect", None)
        if not callable(connect_fn):
            raise HTTPException(status_code=503, detail="交易日历服务未初始化")
        conn = connect_fn()
        try:
            day = calendar_latest_trade_date(conn, on_or_before)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            conn.close()
        return {"trade_date": day.isoformat()}

    @app.get("/api/calendar/latest-data-date")
    def get_calendar_latest_data_date() -> dict[str, str]:
        day = cast(Any, repo).latest_data_trade_date()
        return {"trade_date": day.isoformat()}

    @app.get("/api/replay/latest-trade-date")
    def get_latest_trade_date() -> dict[str, str]:
        return {"trade_date": cast(Any, repo).latest_trade_date().isoformat()}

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

    @app.get("/api/market/volume", response_model=MarketVolumeResponse)
    def get_market_volume(
        start: Annotated[date, Query()],
        end: Annotated[date, Query()],
    ) -> MarketVolumeResponse:
        return MarketVolumeResponse(**repo.market_volume(start, end))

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

    @app.post(
        "/api/pipeline/runs",
        response_model=PipelineRunStarted,
        response_model_exclude_none=True,
        status_code=202,
    )
    def start_pipeline_run(request: PipelineRunStartRequest) -> PipelineRunStarted:
        if run_service is None:
            raise HTTPException(status_code=503, detail="运行服务未初始化")
        if task_service is not None and queue_pipeline_requests:
            task, _ = _create_task("daily_pipeline", request.model_dump(mode="json"))
            return PipelineRunStarted(
                trade_date=request.trade_date.isoformat(),
                mode=request.mode,
                status=task["status"],
                task_id=task["task_id"],
            )
        try:
            payload = run_service.start(
                request.trade_date,
                mode=request.mode,
                force=request.force,
                fund_flow_backfill_days=request.fund_flow_backfill_days,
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
        if run_service is not None and run_service.request_cancel(run_id):
            return PipelineRunSummary(**repo.pipeline_run(run_id))
        return PipelineRunSummary(**repo.abandon_pipeline_run(run_id))

    # ---- 统一任务中心 ----

    def _run_at(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("run_at 必须包含时区")
        if value.astimezone(UTC) < datetime.now(UTC):
            raise ValueError("计划执行时间不能早于当前时间")
        return value

    def _normalize_task(
        template: str, params: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str, int | None]:
        progress_total: int | None = None
        if template == "daily_ingest":
            normalized = normalize_ingest_params(params)
            name = (
                "全市场日线拉取"
                if normalized["all_market"]
                else f"日线拉取（{len(normalized['symbols'])} 只）"
            )
            progress_total = None if normalized["all_market"] else len(normalized["symbols"])
        elif template == "replay_ingest":
            normalized = normalize_replay_params(params)
            name = f"复盘数据准备（{normalized['start']} ~ {normalized['end']}）"
        elif template == "strategy_backtest":
            request = BacktestRunRequest.model_validate(params)
            normalized = request.model_dump(exclude_none=True)
            name = f"策略 {request.strategy_id} 回测"
            progress_total = 1
        elif template == "daily_pipeline":
            request = PipelineRunStartRequest.model_validate(params)
            normalized = request.model_dump(mode="json")
            name = f"日终链路 {request.trade_date}"
        elif template == "board_refresh":
            normalized = normalize_board_params(params)
            name = f"板块归属刷新（{normalized['snap_date']}）"
            progress_total = len(BOARD_STEPS)
        elif template == "anchor_check":
            normalized = normalize_anchor_params(params)
            name = f"沪深300等权锚点（{normalized['trade_date']}）"
        elif template == "index_refresh":
            normalized = normalize_index_params(params)
            name = f"大盘指数刷新（{normalized['trade_date']}）"
            progress_total = len(normalized["codes"])
        elif template == "social_ingest":
            normalized = normalize_social_params(params)
            name = f"社区舆情采集（{normalized['trade_date']}）"
            progress_total = max(1, len(normalized["symbols"]))
        elif template == "social_watch":
            normalized = normalize_social_watch_params(params)
            name = f"博主发言监听（{normalized['trade_date']}）"
            progress_total = len(normalized["author_ids"]) or None
        elif template == "walk_forward":
            normalized = normalize_walk_forward_params(params)
            if normalized["strategy_id"] is not None:
                name = f"策略 {normalized['strategy_id']} walk-forward 复验"
                progress_total = 1
            else:
                name = "全部启用策略 walk-forward 复验"
                progress_total = None
        else:
            raise ValueError(f"未知任务模板 {template!r}")
        return normalized, name, progress_total

    def _create_task(
        template: str,
        params: Mapping[str, Any],
        *,
        run_at: datetime | None = None,
        idempotency_key: str | None = None,
        parent_task_id: int | None = None,
        task_owner_id: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        tasks = _tasks()
        if task_owner_id is not None and idempotency_key:
            digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
            idempotency_key = f"backtest:{task_owner_id}:{digest}"
        existing = tasks.find_idempotent(idempotency_key)
        if existing is not None:
            return existing, False
        scheduled_at = _run_at(run_at)
        normalized, name, progress_total = _normalize_task(template, params)
        if task_owner_id is not None:
            normalized["owner"] = task_owner_id
        task = tasks.create(
            name=name,
            kind=template,
            params=normalized,
            progress_total=progress_total,
            parent_task_id=parent_task_id,
            run_at=scheduled_at,
            idempotency_key=idempotency_key,
        )
        created = int(task["task_id"]) != int(existing["task_id"]) if existing else True
        if created and parent_task_id is not None and template != "daily_pipeline":
            tasks.copy_successful_work_items(int(task["task_id"]), parent_task_id)
        if dispatcher is not None:
            dispatcher.wake()
        return task, created

    def _task_http(*args: Any, **kwargs: Any) -> TaskRunResponse:
        try:
            task, _ = _create_task(*args, **kwargs)
            return TaskRunResponse(**task)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ---- 持久任务配置：配置定义与执行记录分离 ----

    @app.get("/api/task-definitions", response_model=list[TaskDefinitionResponse])
    def list_task_definitions(
        limit: Annotated[int, Query(ge=1, le=500)] = 200,
    ) -> list[TaskDefinitionResponse]:
        return [TaskDefinitionResponse(**item) for item in _definitions().list(limit=limit)]

    @app.post(
        "/api/task-definitions",
        response_model=TaskDefinitionMutationResponse,
        status_code=202,
    )
    def create_task_definition(
        request: TaskDefinitionCreateRequest,
    ) -> TaskDefinitionMutationResponse:
        try:
            candidate = dict(request.params)
            periodic = request.schedule_type in PERIODIC_SCHEDULES
            if periodic:
                placeholder = "2000-01-01"  # 仅用于校验周期模板，实际日期在物化时解析
                if request.template in ("daily_ingest", "replay_ingest"):
                    candidate.update(start=placeholder, end=placeholder)
                else:
                    candidate["trade_date"] = placeholder
            normalized, _, _ = _normalize_task(request.template, candidate)
            if periodic:
                for key in ("start", "end", "trade_date"):
                    normalized.pop(key, None)
            options = request.model_dump(exclude={"name", "template", "params"})
            definition, tasks = _definitions().create(
                name=request.name,
                kind=request.template,
                params=normalized,
                **options,
            )
            if tasks and dispatcher is not None:
                dispatcher.wake()
            return TaskDefinitionMutationResponse(
                definition=TaskDefinitionResponse(**definition),
                tasks=[TaskRunResponse(**task) for task in tasks],
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post(
        "/api/task-definitions/backtest",
        response_model=TaskDefinitionBatchResponse,
        status_code=202,
    )
    def create_backtest_definitions(
        request: BacktestDefinitionCreateRequest,
    ) -> TaskDefinitionBatchResponse:
        try:
            strategies = (
                repo.list_strategies("active")
                if request.all_strategies
                else [{"strategy_id": request.strategy_id, "name": f"策略 {request.strategy_id}"}]
            )
            if not strategies:
                raise ValueError("没有可回测的策略")
            common = request.model_dump(
                exclude={
                    "all_strategies",
                    "strategy_id",
                    "run_at",
                    "idempotency_key",
                    "name",
                    "schedule_type",
                    "depends_on_definition_ids",
                },
                exclude_none=True,
            )
            definitions: list[TaskDefinitionResponse] = []
            tasks: list[TaskRunResponse] = []
            for strategy in strategies:
                strategy_id = int(strategy["strategy_id"])
                normalized, _, _ = _normalize_task(
                    "strategy_backtest", {"strategy_id": strategy_id, **common}
                )
                definition, created_tasks = _definitions().create(
                    name=f"{request.name.strip()} · {strategy.get('name') or strategy_id}",
                    kind="strategy_backtest",
                    params=normalized,
                    schedule_type=request.schedule_type,
                    run_at=request.run_at,
                    depends_on_definition_ids=request.depends_on_definition_ids,
                )
                definitions.append(TaskDefinitionResponse(**definition))
                tasks.extend(TaskRunResponse(**task) for task in created_tasks)
            if tasks and dispatcher is not None:
                dispatcher.wake()
            return TaskDefinitionBatchResponse(
                definitions=definitions, tasks=tasks, created=len(definitions)
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.patch(
        "/api/task-definitions/{definition_id}",
        response_model=TaskDefinitionResponse,
    )
    def update_task_definition(
        definition_id: int, request: TaskDefinitionUpdateRequest
    ) -> TaskDefinitionResponse:
        try:
            updates = request.model_dump(exclude_unset=True)
            if request.params is not None:
                current = _definitions().get(definition_id)
                schedule_type = request.schedule_type or str(current["schedule_type"])
                kind = str(current["kind"])
                candidate = dict(request.params)
                periodic = schedule_type in PERIODIC_SCHEDULES
                if periodic:
                    placeholder = "2000-01-01"
                    if kind in ("daily_ingest", "replay_ingest"):
                        candidate.update(start=placeholder, end=placeholder)
                    else:
                        candidate["trade_date"] = placeholder
                normalized, _, _ = _normalize_task(kind, candidate)
                if periodic:
                    for key in ("start", "end", "trade_date"):
                        normalized.pop(key, None)
                updates["params"] = normalized
            return TaskDefinitionResponse(**_definitions().update(definition_id, **updates))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.delete("/api/task-definitions/{definition_id}", status_code=204)
    def delete_task_definition(definition_id: int) -> Response:
        try:
            _definitions().delete(definition_id)
            return Response(status_code=204)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post(
        "/api/task-definitions/{definition_id}/run",
        response_model=TaskRunResponse,
        status_code=202,
    )
    def run_task_definition(
        definition_id: int, request: TaskDefinitionRunRequest | None = None
    ) -> TaskRunResponse:
        try:
            task = _definitions().run_now(
                definition_id, target_date=request.target_date if request else None
            )
            if dispatcher is not None:
                dispatcher.wake()
            return TaskRunResponse(**task)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/tasks", response_model=list[TaskRunResponse])
    def list_tasks(
        status: Annotated[str | None, Query()] = None,
        kind: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[TaskRunResponse]:
        return [
            TaskRunResponse(**item) for item in _tasks().list(limit=limit, status=status, kind=kind)
        ]

    @app.post("/api/tasks", response_model=TaskRunResponse, status_code=202)
    def create_task(request: TaskCreateRequest, http_request: Request) -> TaskRunResponse:
        return _task_http(
            request.template,
            request.params,
            run_at=request.run_at,
            idempotency_key=request.idempotency_key,
            task_owner_id=_owner(http_request) if request.template == "strategy_backtest" else None,
        )

    @app.post("/api/tasks/backtest", response_model=TaskBatchResponse, status_code=202)
    def create_backtest_tasks(
        request: BacktestBatchCreateRequest, http_request: Request
    ) -> TaskBatchResponse:
        try:
            owner = _owner(http_request)
            if request.all_strategies:
                strategies = (
                    repo.list_strategies("active", owner_id=owner)
                    if owner is not None
                    else repo.list_strategies("active")
                )
            elif request.strategy_id is not None:
                strategies = [{"strategy_id": request.strategy_id}]
            else:
                raise ValueError("缺少策略 ID")
            if not strategies:
                raise ValueError("没有可回测的策略")
            common = request.model_dump(
                exclude={"all_strategies", "strategy_id", "run_at", "idempotency_key"},
                exclude_none=True,
            )
            created = 0
            tasks: list[TaskRunResponse] = []
            for strategy in strategies:
                strategy_id = int(strategy["strategy_id"])
                key = (
                    f"{request.idempotency_key}:{strategy_id}" if request.idempotency_key else None
                )
                task, was_created = _create_task(
                    "strategy_backtest",
                    {"strategy_id": strategy_id, **common},
                    run_at=request.run_at,
                    idempotency_key=key,
                    task_owner_id=owner,
                )
                created += int(was_created)
                tasks.append(TaskRunResponse(**task))
            return TaskBatchResponse(tasks=tasks, created=created, reused=len(tasks) - created)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/tasks/{task_id}", response_model=TaskRunResponse)
    def get_task(task_id: int) -> TaskRunResponse:
        return TaskRunResponse(**_tasks().get(task_id))

    @app.get("/api/tasks/{task_id}/logs", response_model=list[TaskLogResponse])
    def get_task_logs(
        task_id: int,
        limit: Annotated[int, Query(ge=1, le=2000)] = 500,
    ) -> list[TaskLogResponse]:
        return [TaskLogResponse(**item) for item in _tasks().logs(task_id, limit=limit)]

    @app.get("/api/tasks/{task_id}/work-items", response_model=list[TaskWorkItemResponse])
    def get_task_work_items(task_id: int) -> list[TaskWorkItemResponse]:
        return [TaskWorkItemResponse(**item) for item in _tasks().work_items(task_id)]

    @app.post("/api/tasks/{task_id}/pause", response_model=TaskRunResponse)
    def pause_task(task_id: int) -> TaskRunResponse:
        return TaskRunResponse(**_tasks().pause(task_id))

    @app.post("/api/tasks/{task_id}/resume", response_model=TaskRunResponse)
    def resume_task(task_id: int) -> TaskRunResponse:
        task = _tasks().resume(task_id)
        if dispatcher is not None:
            dispatcher.wake()
        return TaskRunResponse(**task)

    @app.post("/api/tasks/{task_id}/cancel", response_model=TaskRunResponse)
    def cancel_task(task_id: int) -> TaskRunResponse:
        if run_service is not None:
            return TaskRunResponse(**run_service.cancel_task(task_id))
        return TaskRunResponse(**_tasks().cancel(task_id))

    @app.delete("/api/tasks/{task_id}", status_code=204)
    def delete_task(task_id: int) -> Response:
        _tasks().delete(task_id)
        return Response(status_code=204)

    @app.post("/api/tasks/{task_id}/abandon", response_model=TaskRunResponse)
    def abandon_task(task_id: int) -> TaskRunResponse:
        if run_service is not None:
            return TaskRunResponse(**run_service.abandon_task(task_id))
        return TaskRunResponse(**_tasks().abandon(task_id))

    @app.post("/api/tasks/{task_id}/retry", response_model=TaskRunResponse, status_code=202)
    def retry_task(task_id: int) -> TaskRunResponse:
        original = _tasks().get(task_id)
        if original["status"] not in ("succeeded", "failed", "cancelled", "abandoned"):
            raise HTTPException(status_code=409, detail="只有已结束任务可以重新执行")
        tasks = _tasks()
        idempotency_key = f"retry:{task_id}"
        existing = tasks.find_idempotent(idempotency_key)
        if existing is not None:
            return TaskRunResponse(**existing)
        try:
            task = tasks.create(
                name=str(original["name"]),
                kind=str(original["kind"]),
                params=original["params"],
                progress_total=original["progress_total"],
                parent_task_id=task_id,
                idempotency_key=idempotency_key,
                definition_id=original["definition_id"],
                depends_on_definition_ids=original["depends_on_definition_ids"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if original["kind"] != "daily_pipeline":
            tasks.copy_successful_work_items(int(task["task_id"]), task_id)
        if dispatcher is not None:
            dispatcher.wake()
        return TaskRunResponse(**task)

    # ---- K 线双盲训练 ----

    @app.get(
        "/api/kline-training/career",
        response_model=KlineTrainingCareerResponse,
        response_model_exclude_none=True,
    )
    def get_kline_training_career(http_request: Request) -> KlineTrainingCareerResponse:
        return KlineTrainingCareerResponse(
            **repo.get_kline_training_career(owner_key=_personal_key(http_request))
        )

    @app.post(
        "/api/kline-training/sessions",
        response_model=KlineTrainingSessionResponse,
        response_model_exclude_none=True,
        status_code=201,
    )
    def create_kline_training_session(
        http_request: Request,
        request: KlineTrainingCreateRequest | None = None,
        ma: Annotated[str | None, Query()] = None,
    ) -> KlineTrainingSessionResponse:
        period = request.period if request is not None else "day"
        total_bars = request.total_bars if request is not None else 150
        return KlineTrainingSessionResponse(
            **repo.create_kline_training(
                period=period,
                total_bars=total_bars,
                ma_windows=_parse_ma_query(ma),
                owner_key=_personal_key(http_request),
            )
        )

    @app.get(
        "/api/kline-training/sessions",
        response_model=list[KlineTrainingSessionSummary],
        response_model_exclude_none=True,
    )
    def list_kline_training_sessions(
        http_request: Request,
        status: Annotated[Literal["active", "finished"] | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> list[KlineTrainingSessionSummary]:
        return [
            KlineTrainingSessionSummary(**item)
            for item in repo.list_kline_training(
                status=status,
                limit=limit,
                owner_key=_personal_key(http_request),
            )
        ]

    @app.get(
        "/api/kline-training/sessions/{session_id}",
        response_model=KlineTrainingSessionResponse,
        response_model_exclude_none=True,
    )
    def get_kline_training_session(
        http_request: Request,
        session_id: UUID,
        period: Annotated[TrainingPeriod | None, Query()] = None,
        ma: Annotated[str | None, Query()] = None,
    ) -> KlineTrainingSessionResponse:
        return KlineTrainingSessionResponse(
            **repo.get_kline_training(
                str(session_id),
                period=period,
                ma_windows=_parse_ma_query(ma),
                owner_key=_personal_key(http_request),
            )
        )

    @app.get(
        "/api/kline-training/sessions/{session_id}/bars",
        response_model=KlineTrainingBarPage,
        response_model_exclude_none=True,
    )
    def get_kline_training_bars(
        http_request: Request,
        session_id: UUID,
        cursor: Annotated[int, Query(ge=-1)],
        direction: Annotated[Literal["before", "after"], Query()],
        limit: Annotated[int, Query(ge=1, le=200)] = 80,
        period: Annotated[TrainingPeriod | None, Query()] = None,
        ma: Annotated[str | None, Query()] = None,
    ) -> KlineTrainingBarPage:
        return KlineTrainingBarPage(
            **repo.get_kline_training_bars(
                str(session_id),
                cursor=cursor,
                direction=direction,
                limit=limit,
                period=period,
                ma_windows=_parse_ma_query(ma),
                owner_key=_personal_key(http_request),
            )
        )

    @app.get(
        "/api/kline-training/sessions/{session_id}/chip-distribution",
        response_model=KlineTrainingChipDistribution,
        response_model_exclude_none=True,
    )
    def get_kline_training_chips(
        http_request: Request,
        session_id: UUID,
        cursor: Annotated[int, Query(ge=0)],
        period: Annotated[TrainingPeriod, Query()] = "day",
        window: Annotated[int, Query(ge=30, le=250)] = 120,
    ) -> KlineTrainingChipDistribution:
        return KlineTrainingChipDistribution(
            **repo.get_kline_training_chips(
                str(session_id),
                period=period,
                cursor=cursor,
                window=window,
                owner_key=_personal_key(http_request),
            )
        )

    @app.get(
        "/api/kline-training/sessions/{session_id}/drawings",
        response_model=KlineDrawingsResponse,
    )
    def get_kline_training_drawings(
        http_request: Request,
        session_id: UUID,
        period: Annotated[str, Query(min_length=1, max_length=8)] = "day",
    ) -> KlineDrawingsResponse:
        return KlineDrawingsResponse.model_validate(
            {
                "drawings": repo.get_kline_training_drawings(
                    str(session_id),
                    period,
                    owner_key=_personal_key(http_request),
                )
            }
        )

    @app.put(
        "/api/kline-training/sessions/{session_id}/drawings",
        response_model=KlineDrawingsResponse,
    )
    def save_kline_training_drawings(
        http_request: Request,
        session_id: UUID,
        request: KlineDrawingsRequest,
        period: Annotated[str, Query(min_length=1, max_length=8)] = "day",
    ) -> KlineDrawingsResponse:
        return KlineDrawingsResponse.model_validate(
            {
                "drawings": repo.save_kline_training_drawings(
                    str(session_id),
                    period,
                    [item.model_dump() for item in request.drawings],
                    owner_key=_personal_key(http_request),
                )
            }
        )

    @app.post(
        "/api/kline-training/sessions/{session_id}/actions",
        response_model=KlineTrainingSessionResponse,
        response_model_exclude_none=True,
    )
    def act_kline_training_session(
        http_request: Request,
        session_id: UUID,
        request: KlineTrainingActionRequest,
        ma: Annotated[str | None, Query()] = None,
    ) -> KlineTrainingSessionResponse:
        return KlineTrainingSessionResponse(
            **repo.act_kline_training(
                str(session_id),
                request.action,
                request.expected_revision,
                period=request.period,
                position=request.position,
                ma_windows=_parse_ma_query(ma),
                owner_key=_personal_key(http_request),
            )
        )

    @app.post(
        "/api/kline-training/sessions/{session_id}/finish",
        response_model=KlineTrainingSessionResponse,
        response_model_exclude_none=True,
    )
    def finish_kline_training_session(
        http_request: Request,
        session_id: UUID,
        request: KlineTrainingFinishRequest,
        ma: Annotated[str | None, Query()] = None,
    ) -> KlineTrainingSessionResponse:
        return KlineTrainingSessionResponse(
            **repo.finish_kline_training(
                str(session_id),
                request.expected_revision,
                period=request.period,
                ma_windows=_parse_ma_query(ma),
                owner_key=_personal_key(http_request),
            )
        )

    # ---- 个股行情 ----

    @app.websocket("/ws/stocks/{symbol}/bars")
    async def stock_bars(
        websocket: WebSocket,
        symbol: str,
        view: Literal["kline", "intraday"] = "kline",
        period: Literal["day", "week", "month"] = "day",
        adjust: Literal["qfq", "hfq", "raw"] = "qfq",
        ma: str | None = None,
    ) -> None:
        if auth_required and auth_store is not None:
            token = websocket.cookies.get(SESSION_COOKIE)
            user = (
                await run_in_threadpool(auth_store.session_user, session_digest(token))
                if token
                else None
            )
            if user is None:
                await websocket.close(code=4401)
                return
        await websocket.accept()
        try:
            ma_windows = parse_ma_windows(ma)
        except ValueError as exc:
            await websocket.send_json(
                {"type": "status", "seq": 0, "status": "error", "reason": str(exc)}
            )
            await websocket.close()
            return
        if not realtime_hub.available:
            await websocket.send_json(
                {
                    "type": "status",
                    "seq": 0,
                    "status": "unavailable",
                    "reason": realtime_hub.reason or "实时行情源不可用",
                }
            )
            await websocket.close()
            return

        queue = realtime_hub.subscribe(symbol, view=view, period=period, adjust=adjust)
        snapshots: dict[str, dict[str, Any]] = {}

        async def wait_for_disconnect() -> None:
            while True:
                event = await websocket.receive()
                if event["type"] == "websocket.disconnect":
                    return

        disconnect_task = asyncio.create_task(wait_for_disconnect())
        try:
            await websocket.send_json(
                {
                    "type": "ready",
                    "seq": 0,
                    "symbol": symbol.upper(),
                    "view": view,
                    "period": period,
                    "adjust": adjust,
                }
            )
            while True:
                message_task = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    (message_task, disconnect_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if disconnect_task in done:
                    message_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await message_task
                    break
                message = message_task.result()
                if message.get("type") == "bar" and view == "kline":
                    minute = message["bar"]
                    snapshots[minute["time"]] = {
                        "datetime": minute["time"],
                        **{
                            key: minute[key]
                            for key in ("open", "high", "low", "close", "volume", "amount")
                        },
                    }
                    try:
                        calculated = await asyncio.to_thread(
                            repo.stock_realtime_bars,
                            symbol,
                            list(snapshots.values()),
                            period,
                            adjust,
                            ma_windows,
                        )
                    except Exception as exc:  # noqa: BLE001 - 单根失败保留连接与历史图
                        message = {
                            "type": "status",
                            "seq": message["seq"],
                            "status": "error",
                            "reason": str(exc) or type(exc).__name__,
                        }
                    else:
                        message = {**message, **calculated}
                await websocket.send_json(message)
        except WebSocketDisconnect:
            pass
        finally:
            realtime_hub.unsubscribe(symbol, queue)
            disconnect_task.cancel()
            with suppress(asyncio.CancelledError):
                await disconnect_task

    @app.get("/api/stocks/{symbol}/overview")
    def stock_overview(symbol: str) -> dict[str, Any]:
        return repo.stock_overview(symbol)

    @app.get("/api/stocks/{symbol}/kline")
    def stock_kline(
        symbol: str,
        period: Annotated[
            Literal["day", "week", "month", "year", "1", "5", "10", "15", "30", "60"], Query()
        ] = "day",
        adjust: Annotated[Literal["qfq", "hfq", "raw"], Query()] = "qfq",
        limit: Annotated[int, Query(ge=30, le=1500)] = 250,
        start: Annotated[date | None, Query()] = None,
        end: Annotated[date | None, Query()] = None,
        ma: Annotated[str | None, Query()] = None,
    ) -> dict[str, Any]:
        if start is not None and end is not None and start > end:
            raise HTTPException(status_code=422, detail="起始日晚于结束日")
        return repo.stock_kline(
            symbol,
            period,
            adjust,
            limit,
            start=start,
            end=end,
            ma_windows=_parse_ma_query(ma),
        )

    @app.get("/api/stocks/{symbol}/drawings", response_model=KlineDrawingsResponse)
    def get_stock_drawings(
        http_request: Request,
        symbol: str,
        period: Annotated[str, Query(min_length=1, max_length=8)] = "day",
        adjust: Annotated[Literal["qfq", "hfq", "raw"], Query()] = "qfq",
    ) -> KlineDrawingsResponse:
        return KlineDrawingsResponse.model_validate(
            {
                "drawings": repo.get_stock_drawings(
                    symbol,
                    period,
                    adjust,
                    owner_key=_personal_key(http_request),
                )
            }
        )

    @app.put("/api/stocks/{symbol}/drawings", response_model=KlineDrawingsResponse)
    def save_stock_drawings(
        http_request: Request,
        symbol: str,
        request: KlineDrawingsRequest,
        period: Annotated[str, Query(min_length=1, max_length=8)] = "day",
        adjust: Annotated[Literal["qfq", "hfq", "raw"], Query()] = "qfq",
    ) -> KlineDrawingsResponse:
        return KlineDrawingsResponse.model_validate(
            {
                "drawings": repo.save_stock_drawings(
                    symbol,
                    period,
                    adjust,
                    [item.model_dump() for item in request.drawings],
                    owner_key=_personal_key(http_request),
                )
            }
        )

    @app.get("/api/stocks/{symbol}/intraday")
    def stock_intraday(symbol: str, date: date | None = None) -> dict[str, Any]:
        return repo.stock_intraday(symbol, date)

    @app.get("/api/stocks/{symbol}/chip-distribution")
    def stock_chips(
        symbol: str,
        window: Annotated[int, Query(ge=30, le=250)] = 120,
        end: date | None = None,
    ) -> dict[str, Any]:
        return repo.stock_chips(symbol, window, end)

    @app.get("/api/stocks/{symbol}/fund-flow")
    def stock_fund_flow(
        symbol: str,
        limit: Annotated[int, Query(ge=5, le=250)] = 120,
    ) -> dict[str, Any]:
        return repo.stock_fund_flow(symbol, limit)

    @app.get("/api/stocks/{symbol}/f10")
    def stock_f10(
        symbol: str,
        limit: Annotated[int, Query(ge=4, le=40)] = 12,
    ) -> dict[str, Any]:
        return repo.stock_f10(symbol, limit)

    @app.get("/api/stocks/{symbol}/lhb-history")
    def stock_lhb_history(
        symbol: str,
        limit: Annotated[int, Query(ge=1, le=60)] = 20,
    ) -> dict[str, Any]:
        """个股历史上榜记录（日期倒序），供下钻弹窗 / 详情页龙虎榜按钮使用。"""
        return repo.stock_lhb_history(symbol, limit)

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
        request: Request,
        trade_date: Annotated[date | None, Query()] = None,
        group_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> WatchlistResponse:
        payload = (
            repo.watchlist(trade_date, owner_id=_owner(request))
            if group_id is None
            else repo.watchlist(trade_date, group_id, owner_id=_owner(request))
        )
        return WatchlistResponse(**payload)

    @app.post("/api/watchlist", response_model=WatchlistAddResponse)
    def add_watchlist(request: WatchlistAddRequest, http_request: Request) -> WatchlistAddResponse:
        try:
            payload = (
                repo.watchlist_add(request.symbol, request.note, owner_id=_owner(http_request))
                if request.group_id is None
                else repo.watchlist_add(
                    request.symbol,
                    request.note,
                    request.group_id,
                    owner_id=_owner(http_request),
                )
            )
            return WatchlistAddResponse(**payload)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/watchlist/{symbol}")
    def remove_watchlist(
        symbol: str,
        http_request: Request,
        group_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> dict[str, Any]:
        try:
            return (
                repo.watchlist_remove(symbol, owner_id=_owner(http_request))
                if group_id is None
                else repo.watchlist_remove(symbol, group_id, owner_id=_owner(http_request))
            )
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/watchlist/import/preview")
    def preview_watchlist(request: WatchlistPreviewRequest) -> dict[str, str]:
        from quant.watchlist.preview import preview

        try:
            return {"text": preview(request.kind, request.encoded)}
        except ImportError as exc:
            raise HTTPException(503, "缺少可选导入依赖") from exc
        except Exception as exc:
            raise HTTPException(422, "文件解析失败，请检查文件内容及本地识别配置") from exc

    @app.post("/api/watchlist/import", response_model=WatchlistImportResponse)
    def import_watchlist(
        request: WatchlistImportRequest,
        http_request: Request,
    ) -> WatchlistImportResponse:
        try:
            payload = (
                repo.watchlist_import(request.text, owner_id=_owner(http_request))
                if request.group_id is None
                else repo.watchlist_import(
                    request.text,
                    request.group_id,
                    owner_id=_owner(http_request),
                )
            )
            return WatchlistImportResponse(**payload)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/watchlist/groups")
    def watchlist_groups(http_request: Request) -> list[dict[str, Any]]:
        return repo.watchlist_groups(owner_id=_owner(http_request))  # type: ignore[attr-defined]

    @app.post("/api/watchlist/groups", status_code=201)
    def create_watchlist_group(
        request: WatchlistGroupRequest,
        http_request: Request,
    ) -> dict[str, Any]:
        return repo.watchlist_group_create(  # type: ignore[attr-defined]
            request.name.strip(),
            owner_id=_owner(http_request),
        )

    @app.post("/api/watchlist/groups/{group_id}/rename")
    def rename_watchlist_group(
        group_id: int,
        request: WatchlistGroupRequest,
        http_request: Request,
    ) -> dict[str, Any]:
        return repo.watchlist_group_rename(  # type: ignore[attr-defined]
            group_id,
            request.name.strip(),
            owner_id=_owner(http_request),
        )

    @app.post("/api/watchlist/groups/{group_id}/delete")
    def delete_watchlist_group(
        group_id: int,
        request: WatchlistGroupDeleteRequest,
        http_request: Request,
    ) -> dict[str, Any]:
        return repo.watchlist_group_delete(  # type: ignore[attr-defined]
            group_id,
            request.action,
            owner_id=_owner(http_request),
        )

    @app.get("/api/watchlist/membership/{symbol}")
    def watchlist_membership(symbol: str, http_request: Request) -> list[dict[str, Any]]:
        return repo.watchlist_membership(  # type: ignore[attr-defined]
            symbol,
            owner_id=_owner(http_request),
        )

    # ---- 模拟组合（P0；跟随启用策略回放最近 90 个交易日）----

    @app.get("/api/paper/portfolios", response_model=list[PaperPortfolioSummary])
    def list_paper_portfolios(request: Request) -> list[PaperPortfolioSummary]:
        return [
            PaperPortfolioSummary(**item)
            for item in repo.paper_portfolios(owner_id=_owner(request))
        ]

    @app.get("/api/paper/portfolios/{portfolio_id}", response_model=PaperPortfolioDetail)
    def get_paper_portfolio(portfolio_id: int, request: Request) -> PaperPortfolioDetail:
        try:
            return PaperPortfolioDetail(
                **repo.paper_portfolio_detail(portfolio_id, owner_id=_owner(request))
            )
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(
        "/api/paper/portfolios/{portfolio_id}/trades",
        response_model=list[PaperTradeItem],
    )
    def get_paper_portfolio_trades(
        portfolio_id: int,
        request: Request,
        start: Annotated[date | None, Query()] = None,
        end: Annotated[date | None, Query()] = None,
    ) -> list[PaperTradeItem]:
        try:
            return [
                PaperTradeItem(**item)
                for item in repo.paper_portfolio_trades(
                    portfolio_id, start, end, owner_id=_owner(request)
                )
            ]
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(
        "/api/paper/portfolios/{portfolio_id}/symbols/{symbol}/trades",
        response_model=list[PaperTradeItem],
    )
    def get_paper_symbol_trades(
        portfolio_id: int, symbol: str, request: Request
    ) -> list[PaperTradeItem]:
        try:
            return [
                PaperTradeItem(**item)
                for item in repo.paper_portfolio_symbol_trades(
                    portfolio_id, symbol, owner_id=_owner(request)
                )
            ]
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/paper/rebuild", response_model=PaperRebuildResponse)
    def rebuild_paper(
        trade_date: Annotated[date | None, Query()] = None,
    ) -> PaperRebuildResponse:
        return PaperRebuildResponse(**repo.rebuild_paper_portfolios(trade_date))

    # ---- 策略健康与提醒（P0-2；P1-4 在此之上扩展规则与订阅）----

    @app.get("/api/strategy/health", response_model=list[StrategyHealthItem])
    def list_strategy_health(request: Request) -> list[StrategyHealthItem]:
        return [
            StrategyHealthItem(**item) for item in repo.strategy_health(owner_id=_owner(request))
        ]

    @app.post("/api/strategy/health/evaluate", response_model=StrategyHealthEvaluateResponse)
    def run_strategy_health() -> StrategyHealthEvaluateResponse:
        return StrategyHealthEvaluateResponse(**repo.evaluate_strategy_health())

    # ---- 策略 walk-forward 复验（P2-9）----

    @app.get("/api/strategy/walk-forward", response_model=list[WalkForwardRun])
    def list_walk_forward_runs(
        request: Request,
        strategy_id: Annotated[int | None, Query(gt=0)] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[WalkForwardRun]:
        return [
            WalkForwardRun(**item)
            for item in repo.walk_forward_runs(
                strategy_id=strategy_id,
                limit=limit,
                owner_id=_owner(request),
            )
        ]

    @app.get("/api/strategy/walk-forward/{wf_id}", response_model=WalkForwardRun)
    def get_walk_forward_run(wf_id: int, request: Request) -> WalkForwardRun:
        return WalkForwardRun(**repo.walk_forward_run(wf_id, owner_id=_owner(request)))

    @app.post(
        "/api/strategies/{strategy_id}/walk-forward",
        response_model=TaskRunResponse,
        status_code=202,
    )
    def start_strategy_walk_forward(
        strategy_id: int,
        http_request: Request,
    ) -> TaskRunResponse:
        repo.get_strategy(strategy_id, owner_id=_owner(http_request))
        return _task_http("walk_forward", {"strategy_id": strategy_id})

    @app.get("/api/alerts", response_model=AlertListResponse)
    def list_alerts(
        kind: str | None = None,
        severity: str | None = None,
        unread: bool = False,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> AlertListResponse:
        return AlertListResponse(
            **repo.alerts(kind=kind, severity=severity, unread=unread, limit=limit)
        )

    @app.post("/api/alerts/{alert_id}/read", response_model=AlertItem)
    def read_alert(alert_id: int) -> AlertItem:
        return AlertItem(**repo.mark_alert_read(alert_id))

    @app.post("/api/alerts/read-all", response_model=AlertReadResponse)
    def read_all_alerts() -> AlertReadResponse:
        return AlertReadResponse(**repo.mark_all_alerts_read())

    ALERT_KINDS = ("strategy_health", "data_quality", "task", "social", "system")

    def _subscription_payload(subs: dict[str, list[str]]) -> AlertSubscriptionsResponse:
        return AlertSubscriptionsResponse(
            available_channels=_router().channel_names,
            kinds=list(ALERT_KINDS),
            subscriptions=subs,
        )

    @app.get("/api/alerts/rules", response_model=list[AlertRuleItem])
    def list_alert_rules() -> list[AlertRuleItem]:
        return [AlertRuleItem(**row) for row in repo.alert_rules()]

    # 先注册 rules/run，避免被 rules/{rule_key} 抢先匹配
    @app.post("/api/alerts/rules/run", response_model=AlertRulesRunResponse)
    def run_alert_rules() -> AlertRulesRunResponse:
        return AlertRulesRunResponse(**repo.run_alert_rules(router=_router()))

    @app.post("/api/alerts/rules/{rule_key}", response_model=AlertRuleItem)
    def update_alert_rule(rule_key: str, payload: AlertRuleUpdate) -> AlertRuleItem:
        return AlertRuleItem(**repo.set_alert_rule(rule_key, payload.enabled))

    @app.get("/api/alerts/subscriptions", response_model=AlertSubscriptionsResponse)
    def get_alert_subscriptions() -> AlertSubscriptionsResponse:
        return _subscription_payload(repo.alert_subscriptions())

    @app.put("/api/alerts/subscriptions/{kind}", response_model=AlertSubscriptionsResponse)
    def update_alert_subscription(
        kind: str, payload: AlertSubscriptionUpdate
    ) -> AlertSubscriptionsResponse:
        if kind not in ALERT_KINDS:
            raise HTTPException(
                status_code=422,
                detail=f"未知告警类型 {kind!r}，可选：{list(ALERT_KINDS)}",
            )
        available = _router().channel_names
        unknown = [name for name in payload.channels if name not in available]
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"通知通道未配置：{unknown}；可选：{available}",
            )
        subs = repo.set_alert_subscription(kind, payload.channels, available)
        return _subscription_payload(subs)

    @app.get("/api/brief", response_model=DailyBriefResponse)
    def get_daily_brief(
        today: Annotated[date | None, Query()] = None,
    ) -> DailyBriefResponse:
        return DailyBriefResponse(**repo.daily_brief(today))

    @app.get("/api/data/quality", response_model=DataQualityResponse)
    def get_data_quality(
        today: Annotated[date | None, Query()] = None,
    ) -> DataQualityResponse:
        return DataQualityResponse(**repo.data_quality(today))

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

    @app.post("/api/agent/sessions/{session_id}/push")
    def push_agent_session(session_id: str, confirm: bool = False) -> dict:
        if not confirm:
            raise HTTPException(422, "请确认推送会话")
        text = session_markdown(agent_session(session_id))
        return _router().send(NotifyMessage(kind="report", title="问股会话", text=text)).to_dict()

    def session_markdown(session: dict) -> str:
        parts = ["# " + (session.get("title") or "问股会话")]
        for turn in session.get("turns", []):
            if turn["role"] in ("user", "assistant") and turn.get("content"):
                role = "提问" if turn["role"] == "user" else "回答"
                parts.append(f"## {role}\n{turn['content']}")
        return "\n\n".join(parts)

    @app.get("/api/agent/sessions/{session_id}/markdown")
    def export_agent_session(session_id: str) -> dict[str, str]:
        return {"markdown": session_markdown(agent_session(session_id))}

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
    def get_lineage(strategy_id: int, request: Request) -> LineageResponse:
        return LineageResponse(**repo.lineage(strategy_id, owner_id=_owner(request)))

    @app.post("/api/replay", response_model=LineageReplayResponse)
    def post_replay(payload: LineageReplayRequest, request: Request) -> LineageReplayResponse:
        return LineageReplayResponse(
            **repo.replay_lineage(
                payload.strategy_id,
                payload.data_snapshot_date,
                owner_id=_owner(request),
            )
        )

    @app.get("/api/corrections", response_model=CorrectionsResponse)
    def get_corrections(
        factor_name: Annotated[str | None, Query()] = None,
        start: Annotated[date | None, Query()] = None,
        end: Annotated[date | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> CorrectionsResponse:
        return CorrectionsResponse(corrections=repo.corrections(factor_name, start, end, limit))


def _validate_config(payload: Mapping[str, Any], known_factors: set[str] | None = None) -> None:
    errors = validate_strategy_config(payload, known_factors=known_factors)
    if not errors:
        errors = _exit_rule_value_errors(payload)
    if errors:
        raise HTTPException(status_code=422, detail=errors)


def _exit_rule_value_errors(payload: Mapping[str, Any]) -> list[str]:
    """保存/新建时止损、止盈各至少保留一条；读取历史配置不受此限制。"""
    exit_rules = payload.get("exit_rules")
    if not isinstance(exit_rules, Mapping):
        return []
    errors: list[str] = []
    stop_conditions = exit_rules.get("stop_loss_conditions")
    if stop_conditions is not None and not stop_conditions:
        errors.append("启用退出规则时至少需要保留一个止损条件")
    take_profit_conditions = exit_rules.get("take_profit_conditions")
    if take_profit_conditions is not None:
        has_take_profit = bool(take_profit_conditions)
    else:
        has_take_profit = (
            exit_rules.get("take_profit_r") is not None
            or (exit_rules.get("trailing_take_profit") or "none") != "none"
            or bool(exit_rules.get("climax_exit"))
        )
    if not has_take_profit:
        errors.append("启用退出规则时至少需要保留一个止盈条件")
    return errors


def _known_factor_names(repository: Any) -> set[str] | None:
    """策略保存校验的因子清单：优先数据库 active 注册表，测试替身则退回代码包扫描。"""
    getter = getattr(repository, "active_factor_names", None)
    return cast(Callable[[], set[str] | None], getter)() if callable(getter) else None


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
    """静态资源 + History 路由回退（非 API 的无扩展名路径返回 index.html）。

    缓存策略必须显式声明：index.html 走 no-cache（每次回源校验），
    assets 下是内容哈希文件名，可以长缓存。缺少 Cache-Control 时浏览器会按
    启发式缓存 index.html，导致前端改了代码、服务也重启了，页面却还是旧的。
    """

    # 个股详情路由带交易所后缀（/stocks/000001.SZ），不能按「有点即静态文件」
    # 判定——只有真正的静态资源扩展名缺失时才返回 404。
    _STATIC_SUFFIXES = frozenset(
        {
            ".js",
            ".mjs",
            ".css",
            ".map",
            ".html",
            ".txt",
            ".json",
            ".wasm",
            ".png",
            ".jpg",
            ".jpeg",
            ".gif",
            ".svg",
            ".ico",
            ".webp",
            ".woff",
            ".woff2",
            ".ttf",
            ".otf",
            ".eot",
            ".mp4",
            ".webm",
        }
    )

    async def get_response(self, path: str, scope: Any) -> Response:
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404 or not self._is_spa_path(path):
                raise
            return _with_cache_headers(
                await super().get_response("index.html", scope), "index.html"
            )
        if response.status_code == 404 and self._is_spa_path(path):
            return _with_cache_headers(
                await super().get_response("index.html", scope), "index.html"
            )
        return _with_cache_headers(response, path)

    @classmethod
    def _is_spa_path(cls, path: str) -> bool:
        normalized = path.lstrip("/")
        if normalized.startswith("api/"):
            return False
        return Path(normalized).suffix.lower() not in cls._STATIC_SUFFIXES


def _with_cache_headers(response: Response, resolved_path: str) -> Response:
    if resolved_path.lstrip("/").startswith("assets/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response
