# 30: 资金流与另类数据接入每夜流水线

**What to build:** 新增 `fund_flow` 表（trade_date, symbol, main_net_amount, source）；AkShare `stock_individual_fund_flow_rank` 抓当日全市场、`stock_individual_fund_flow` 补个股近 100 日。`DefaultBackend.ingest()` 在日线同步后按配置刷新：events（按日）、limit_pool、margin、top_traders、fund_flow、valuation；基本面/行业按周/月。`_build_factor_data` 填充 `main_net_flow`。

**Blocked by:** 27, 28, 29

**Status:** done（东财资金流接口网络不可达，备源为同花顺即时排行，见备注）

- [x] fund_flow 表与入库模块，幂等 upsert
- [x] 流水线每夜自动刷新另类数据，单项失败不阻断主链路且计入 failures
- [ ] `main_net_flow_5d` 在近 100 日有非空值（代码路径 + 合成 5 日面板测试通过；真实库只有单日快照，源不提供带日期的历史，见文末复核段）
- [x] `backfill_all.py` 新增 financials/events/valuation/industry/fund_flow 品类
- [x] 流水线测试覆盖"另类刷新失败仍产出榜单"

**执行备注：**
- 新增模块：`quant/data/fund_flow.py`（入库/读取）、`quant/data/ingestion/fund_flow_parse.py`（东财/同花顺字段与金额单位解析）、`quant/data/ingestion/alt_refresh.py`（按数据集隔离失败）。
- 新增脚本：`scripts/ingest_fund_flow.py`（`--date` 当日排行；`--history` 逐票回补，断点续传）。
- `DefaultBackend.ingest()` 新增另类刷新：资金流排行/两融/龙虎榜/涨停池每日一次；事件、估值按 `alt_symbol_limit`（默认 50）逐票；财务/行业按周（marker：`data/alt_refresh_marker.json`）。任何单项失败写入 `failures["alt:*"]` 并使 ingest 步骤 `warn`，不中止主链路。
- `PipelineSettings` 新增 `alt_data`（默认 True）、`alt_symbol_limit`（默认 50）。
- `_build_factor_data` 注入 `main_net_flow`（fund_flow 透视）。
- `backfill_all.py` 新增 5 个品类，复用各入库脚本的子进程与断点文件。
- 真实入库：2026-10-30 全市场资金流 5,217 条（同花顺 `stock_fund_flow_individual`，source=akshare_ths），600519.SH +17.29 亿、000001.SZ +3.06 亿。
- 网络限制：东财 `push2his/push2.eastmoney.com` 在本机被拒连，`stock_individual_fund_flow_rank` / `stock_individual_fund_flow` 均失败，故当日快照回落同花顺（全单净额口径，字段口径已注释）；东财个股历史回补待网络恢复后可用 `--history` 跑通。
- 财务入库顺带修复：`get_financial_series` 误用 `trade_date` 列（应为 `cal_date`）；`store_fetched_reports` 补齐 `total_assets/total_liab`，使 `debt_ratio` 可用。
- 测试：`tests/test_ticket30.py` 8 项通过。

## 2026-11-02 复核：`main_net_flow_5d` 转 review + pin

- 复测源可达性：东财 `stock_individual_fund_flow` / `stock_individual_fund_flow_rank` / `stock_main_fund_flow` / `stock_sector_fund_flow_rank` 全部 `ConnectionError: Remote end closed connection without response`；同花顺 `stock_fund_flow_individual` 的「即时 / 5 日排行 / 10 日排行」三种口径均可用（各 5,217 行）。
- 关键结论：可用源只输出**采集当日的当前窗口排行**，没有带历史日期的接口 ⇒ 逐日主力净流面板只能靠每夜快照累积，**历史无法回填**。`fund_flow` 现仅 2026-10-30 单日（5,217 条），故 5 日窗口因子不可能有值——这是数据窗口缺失，不是代码缺陷，也不是因子失效。
- 处置：`factor_registry.status: active → review`，`pinned = true` 并写 `pin_reason`；`factor_lifecycle_log` 两条审计记录（`pin`、`active→review`）由 `scripts.run_factor_lifecycle pin` + 一条同形日志行写入。理由：自动降权任务（票 37）按月度 RankIC 判定，无值因子会被误判为失效因子，pin 后 `evaluate_lifecycle` 返回 `skip`。
- 解除条件：连续 5 个交易日完成另类刷新（`alt:fund_flow` 无 failure）后跑 `scripts/bootstrap_factors.py` + `scripts/recompute_factors --names main_net_flow_5d`，确认有值再把状态改回 active 并 unpin。当前无策略配置引用该因子，挂起不影响出榜。

## 2026-11-02 补记：单标的硬超时（另类刷新卡死 26 分钟）

首次真实全市场主链路（`pipeline_run` #5，2026-10-30，`degraded`，19:18:14→20:18:18）暴露：`ingest` 步骤独占 47 分 24 秒，其中另类刷新的**逐票财务循环**在最后一条日志（19:38:42，`000096.SZ 财务`）之后整整 **26 分 56 秒**没有任何输出，下一条日志已是 20:05:38 的行业快照（`sw_industry_map 落库 5221 条`）——即财务子步骤卡在该处，占整次运行 60 分 04 秒的 45%。

- 根因（实测，不是推测）：`ss -tnp` 显示该连接处于 `CLOSE_WAIT`（对端已半关），`strace -p` 挂在 `recvfrom` 上不再返回。akshare 的 `requests` 调用**不带 socket 超时**，所以服务端不回不关时，`requests` 会永远等在 `read()`；本进程的 `try/except` 与重试计数都没有机会执行。
- 处置：`quant/data/ingestion/alt_refresh.py` 新增
  - `StalledFetch(TimeoutError)` 与 `fetch_budget(seconds)` 上下文管理器——POSIX 主线程内用 `setitimer(ITIMER_REAL)` + SIGALRM 打断阻塞（PEP 475：信号处理器抛异常后不重启系统调用），非主线程或无 `SIGALRM` 时退化为无超时，不误伤调用方；`finally` 里同时撤销定时器与恢复原 handler。
  - `AltRefreshSettings.per_symbol_timeout: int = 60`，`guarded(kind, fn, symbol)` 包住 events/valuation/financials 三个逐票循环：超时只丢这一只票、计入 `failures[f"{kind}:{symbol}"]`，其余继续。
  - `PipelineSettings.alt_per_symbol_timeout`（默认 60，负数校验报错）经 `DefaultBackend` 注入。
- 为什么不用线程超时：把阻塞调用丢进线程并 `join(timeout)` 只是假装放弃——线程仍卡在 `recvfrom` 上且无法取消，一夜 50 只票会攒出几十个僵尸线程；SIGALRM 是唯一能真正打断主线程系统调用的手段。
- 连带约束：`conn.commit()` 在子步骤结束后才发生，卡死中途被杀会丢掉该子步骤已抓的全部数据（本次 `financials` 最终落 550 条、`valuation` 900 条，即 50 只上限内的全部成功票）。逐票提交会放大写放大，本票不改，记录为已知权衡。
- 测试：`tests/test_ticket30.py` 新增 `test_stalled_symbol_is_cut_by_per_symbol_budget`（真实 SIGALRM，卡死票计入 `failures`、其余票继续、退出后 `signal.getitimer(ITIMER_REAL) == 0`）与 `test_fetch_budget_is_cancelled_on_success`；全文件 **10 项通过**。
- **未验证项**：带超时的版本还没有经过一次真实夜运行——上面这次跑的是修复前的代码。下次夜运行需确认 `ingest` 步骤不再出现 > `per_symbol_timeout` 的空白，且 `failures` 里出现的是 `events:XXX`/`financials:XXX` 这类逐票键。
