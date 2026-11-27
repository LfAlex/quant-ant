# 04: baostock 补源 + 双源切换 + 交叉校验

**What to build:** 交付 baostock 补源适配器（不复权日线 adjustflag=3、逐日 tradestatus/isST 状态）与主备编排：AkShare 失败自动切换 baostock 并记录切换日志；baostock 全市场增量用多进程并行（每 worker 独立 login，无登录态串扰）；双源对不复权价抽样交叉校验，OHLC 差异>0.5% 或成交量差异>5% 进人工审核队列。多进程写法可参考 Sequoia-X 实测（8 进程全市场约 2–3 分钟）。规格：详细设计 §5.1/§5.6。

**Blocked by:** 03 Ingestion 骨架 + AkShare 原始日线

**Status:** accepted（全部验收通过）

- [x] baostock 适配器输出与主源同构（不复权 OHLCV + tradestatus/isST）
- [x] 人为禁用主源后，编排自动切换补源并留下切换日志
- [x] 多进程增量更新全市场日线成功，无重复/丢行
- [x] 构造差异样本可触发审核队列；对账报告落盘（symbol×日期、差异量级）
- [x] 关键字段的源别名不一致有显式映射与校验，不静默错列

**执行备注：**
- baostock 适配器：adjustflag=3 不复权，volume 股→手，输出含 tradestatus/isST
- 主备编排：SourceOrchestrator 自动切换，切换日志落盘 logs/source_switches.jsonl
- 交叉校验：OHLC >0.5% 或 volume >5% 触发审核，报告落盘 logs/cross_validation_report.jsonl
- 多进程脚本：scripts/ingest_daily_mp.py，每 worker 独立 login，spawn 模式
- 27/27 测试通过，ruff lint 通过，pyright 0 error

## 2026-11-02 复核：baostock 限流封禁事故与并行同步收敛

**事故**：为补齐票 08 的 `stock_status`，同时跑了「状态入库 4 workers」+「退市股日线补采 3 workers」。
两作业各自 0.1~0.3s 间隔、合计约 7 个 baostock 会话，触发 `10001011 黑名单用户`——
此后**连 `bs.login()` 都被拒**，状态作业在封禁期间仍继续跑完并只写入了增量前的数据，
看起来在推进、实际零新增。2026-11-02 复测仍是封禁态。

三条结论写进代码与文档，而不是只写在日志里：

1. **封禁 ≠ 无数据**。新增 `quant.data.ingestion.base.SourceBanned`：
   baostock 7 处 `error_code != 0` 的抛出点统一走 `_source_error()`，命中 10001011 抛 `SourceBanned`。
   `call_with_backoff` 对 `SourceBanned` **不重试**（重试只会延长封禁），其余异常维持指数退避。
2. **封禁是账号级的，不能逐票记账**。`scripts/ingest_status.py` 的 worker 遇 `SourceBanned` 直接上抛，
   父进程捕获后立即中止并返回非零，把 5,912 只都写成同一条失败毫无意义。
3. **中止要能续**。新增 `--resume`（按 `stock_status` 最近 30 日已覆盖的 symbol 跳过），
   `--workers` 默认从 4 降到 2、worker 侧 `min_interval` 从 0.1s 提到 0.5s，
   文件头写明红线：**单作业 ≤2 workers，且不与其他 baostock 作业并行**。

**并行同步收敛**：主链路 `DefaultBackend.ingest()` 原先在进程内串行调用 `sync_symbol`，
全市场 5,260 只 × 实测 ~2.2s/只 ≈ **2.2 小时**，超出日终窗口。
把 `scripts/ingest_daily_mp.py` 里的 worker 逻辑提为共用实现
`quant/data.ingestion.daily_sync.sync_symbols_parallel()`（spawn 池、每 worker 独立编排器与
切换日志目录、`workers<=1` 时退回进程内串行），脚本与流水线同一条代码路径，
新增 `PipelineSettings.daily_sync_workers`（默认 6）与 `run_pipeline --daily-sync-workers`。
实测：6 只 / 3 workers / 6s；外推 6 workers 全市场约 32 分钟。
顺带修掉一个只在 `alt_data=False` 时触发的 `KeyError: 'failures'`（`_refresh_alt` 的
`{"skipped": True}` 分支没有该键）。

票面「27/27 测试通过」更新为当前实际：`tests/test_ticket04.py` 17 项（新增封禁识别、
不重试、并行同步分类、主链路走并行同步）、`test_ingestion.py` 9 项、`test_ticket08.py` 21 项、
`test_ticket30.py` 8 项，合计 55 项通过。

### 2026-11-02 补记：封禁熔断落到代码，并行同步有实测数

上面「中止要能续」只解决了脚本侧，进程侧还漏着一半：**封禁命中后仍在逐票登录**。
`BaostockAdapter` 现在记住封禁（`_banned`，`banned` 属性可读），命中 10001011 之后
本进程该源**一次网络请求都不再发起**，直接抛 `SourceBanned`；瞬时类错误不置位，
不会把还能用的账号提前判死（回归：`test_baostock_ban_latch_stops_paying_login_latency`、
`test_baostock_non_ban_error_does_not_latch`）。`logout()` 不清除该标记——封禁是账号状态，
不是会话状态。

为什么值得单独修：另类数据刷新按 50 只逐票走 baostock 补源，未熔断时每次登录尝试
实测约 4 s，光这部分空耗就近 3.5 分钟/夜；而日线侧worker 里同一 bug 会放大到全市场。

并行增量同步的实测数替换掉之前「约 32 分钟」的外推：2026-10-30 全市场 5,575 只、
6 workers，进度日志显示 1000→2000 用时 3m53s、2000→3000 用时 2m19s，
整步约 15~17 分钟；同批另有 17 只空数据、17 只双源均失败
（主源 `IndexError: index 0 is out of bounds`，备源即上述封禁），
失败清单进 `pipeline_run.detail` 而不是静默跳过。

`tests/test_ticket04.py` 由 17 项增至 19 项（新增熔断两项），相关四套合计 57 项通过。
