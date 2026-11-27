# 24: APScheduler 常驻调度

**What to build:** 交付常驻调度进程（独立于 FastAPI 进程）：交易日 15:40（可配）触发日终主链路；非交易日不触发；定时触发与手动触发结果一致；失败重试与告警（钉钉可选，webhook 按策略路由、一策略一机器人）；提供 systemd --user 或 nohup 拉起方式。规格：详细设计 §4/§9。

**Blocked by:** 23 日终主链路 8 步编排

**Status:** done

- [x] 交易日 15:40 自动触发；周末/节假日不触发（日历驱动测试）
- [x] 定时触发与手动触发结果一致
- [x] 失败按重试策略执行并告警（mock webhook 验证）
- [x] 常驻进程稳定性：任务异常不致进程退出，或有明确自愈说明
- [x] 提供拉起脚本或 systemd unit 样例

**执行备注：**

- 新增 `quant/pipeline/scheduler.py`：
  - `SchedulerSettings`：`hour=15, minute=40, timezone=Asia/Shanghai`、`misfire_grace_time=3600`、`coalesce=True`、`max_instances=1`，带参数与时区校验。
  - `PgTradingCalendar`：每次查询独立连接 `trade_calendar`，连接异常不影响下次调用。
  - `DailyPipelineScheduler.run_once`：先判交易日（周末/节假日跳过），再调用注入的 `run_pipeline(day, mode)`；顶层 `except Exception` 记录 + 告警并返回 failed，**常驻进程不退出**，下一次触发照常。
  - `build_scheduler`：`CronTrigger(day_of_week="mon-fri", hour, minute)`，任务 `daily_pipeline`；节假日在任务内二次判定，避免在工作日假日空跑。
- 新增 `scripts/run_scheduler.py`：常驻入口（`--hour/--minute/--timezone/--strategies/--max-retries/--notify/--webhook`），`--once [--date] [--force]` 供手工验证；每次任务通过 `get_conn()` 新建连接与 `DailyPipeline`，避免长连接失效。
- 告警：主链路内的重试/告警复用 `PipelineSettings`（`max_retries` 与 webhook）；`strategy_webhooks` 配置后，失败告警按策略一策略一机器人路由（全局 webhook 同时保留）；成功摘要按 `--notify` 推送。
- 配置：`quant/core/config.py` 新增 `QUANT_STRATEGY_WEBHOOKS`（JSON：策略名 → webhook），`.env.example` 已补注释示例。
- 拉起：`deploy/quant-scheduler.service`（systemd --user，`Restart=always`，`EnvironmentFile=.env`，日志进 journal）；nohup 方式见脚本头注释。
- 测试：`tests/test_ticket24.py` 14 项通过——Cron 15:40 周一至周五、周末/节假日跳过、默认取本地日期、定时与手动结果字节级一致、失败重试 2 次并告警、任务异常两次仍可继续、告警发送失败不抛出、失败按策略路由（global + 双策略）、PG 日历开市/休市/缺日期、systemd 单元存在。全量 368 通过。
- 生产：`systemctl --user enable --now quant-scheduler` 即可；`.env` 需先就绪（数据库、数据目录、可选钉钉 webhook）。
