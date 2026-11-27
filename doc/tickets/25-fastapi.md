# 25: FastAPI 全端点

**What to build:** 交付 FastAPI 服务（仅监听 127.0.0.1、无鉴权、独立进程）：选股榜单（含原因标签/事后胜率）、事后胜率追踪、因子库与 IC/分层/衰减、回测任务提交与报告查询、策略 CRUD+版本+克隆+保存校验、复盘归因、健康检查；Pydantic schema；生产模式静态托管前端产物。端点清单以详细设计 §10.1 为准。

**Blocked by:** 14 因子诊断；23 日终主链路 8 步编排

**Status:** done

- [x] 端点清单（§10.1）全部 smoke 测试通过
- [x] /healthz 可用
- [x] 策略保存走 json_schema 校验，非法配置 4xx 带可读错误
- [x] 回测任务异步提交 + 状态查询
- [x] 存在前端产物时静态托管生效
- [x] 仅监听 127.0.0.1

**执行备注：**

- 新增 `quant/api/`：
  - `schemas.py`：请求/响应 Pydantic 模型（健康、策略、榜单、胜率、因子/IC、回测运行/报告、复盘），`BacktestRunRequest` 对费用/滑点/成交时点做边界校验。
  - `repository.py`：`Repository` 协议 + `PgRepository`。路由只依赖协议，测试注入 `FakeRepository`；读库全部复用既有 `strategy.store`、`factor.registry`、`factor.diagnostics`、`hit_tracking`、`reasons` 模块。
  - `app.py`：`create_app(repo=None, static_dir=None, data_dir=None)`；全部 §10.1 端点；`API_HOST = "127.0.0.1"`。
- 端点：
  - `GET /healthz`（DB 不通返回 503/degraded）；`GET /api/signals?strategy_id=&date=`（date 省略取该策略最新榜单，合并 `entry/hit_summary` 事后字段）；`GET /api/signals/hit-tracking`。
  - `GET /api/factors`、`GET /api/factors/{id}/ic`（id 或因子名均可；读 `data/diagnostics/<factor>/` Parquet）。
  - `GET /api/backtest/runs`、`POST /api/backtest/run`（202，后台线程执行）、`GET /api/backtest/{run_id}/report`。
  - `GET/POST /api/strategies`、`GET /api/strategies/{id}`、`POST /api/strategies/{id}/save`、`POST /api/strategies/{id}/clone`（CRUD + 版本 + 克隆）。
  - `GET /api/replay/{date}`（涨停池/龙虎榜/情绪摘要；缺表时降级为空而非 500）。
- 保存校验：先用 `validate_strategy_config` 校验（未知因子、权重和、字段越界等），失败返回 422 `detail: [可读错误行]`；通过后 `StrategyConfig.from_dict` 落 `strategy_config`（变更自动版本递增）。保存时禁止改策略名（409），同名新版请用克隆。
- 异步回测：`POST /api/backtest/run` 先写 `backtest_run(status=running)`，`threading.Thread(daemon=True)` 后台执行；`DefaultBackend.backtest_inputs` 复用日终后端的因子面板/截面/行情装配，`run_strategy_backtest` 出结果后写 `data/backtests/run_<id>.json`（metrics/nav/trades）并更新 `status=done|failed`；失败原因落在 `metrics.error`，报告端点仍可查。回测股票池按「起始日未退市 + 结束日前已上市」构造，避免幸存者偏差。
- 静态托管：`static_dir`（默认 `web/dist`）存在 `index.html` 时挂载 `/`，API 路由优先；不存在时不挂载。
- 启动：`scripts/run_api.py`（`--port/--static-dir/--data-dir`），固定 `host=API_HOST`，不提供 `0.0.0.0` 选项。
- 依赖：`pyproject.toml` dev 增加 `httpx>=0.27`（TestClient 依赖）。
- 测试：`tests/test_ticket25.py` 21 项通过——OpenAPI 覆盖全部端点、health 200/503、榜单原因标签与事后字段、胜率追踪、因子与 IC、回测提交/状态/报告、保存校验 422 可读错误、改名 409、克隆、复盘、静态托管（存在/不存在）、`API_HOST` 与启动脚本无 `0.0.0.0`。全量 389 通过。
- 联调：真实 PG smoke 通过（`/healthz`、策略/因子/回测列表、复盘）；异步回测实测 `running → failed`（本机尚无因子/基准落盘，错误信息可读），清理了测试策略与运行记录。
- 已知前提：本机 `data/` 仅有 600519.SH 样本、`factor_registry`/`strategy_config` 为空，回测要真正出结果需先完成全市场回溯与因子落盘；API 按状态与错误如实反馈。
