# 22: 事后胜率追踪（U1）

**What to build:** 交付榜单事后胜率追踪（回答"事后对不对"）：对每期榜单（T 日选股）以 T+1 开盘为成本（T+1 涨停买不进则顺延至可买日开盘）、持有窗 1/5/10/20 日、超额 = 累计收益 − 000300 基准累计收益、hit = 超额>0；结果回填 strategy_signal 扩展字段与 hit_tracking 存储，可按策略×持有窗出命中率与平均超额时序。规格：详细设计 §12。

**Blocked by:** 18 ConfigurableStrategy

**Status:** done

- [x] 历史任一日榜单的胜率可回填，持有窗四档齐全
- [x] 涨停顺延规则生效（T+1 一字板的票成本取后续可买日开盘）
- [x] 超额基准为 000300，口径与详细设计 §12 一致
- [x] 重算一致；胜率时序可查询
- [x] 空榜单/全部顺延等边界行为确定

**执行备注：**

- 新增 `quant/backtest/hit_tracking.py`：纯计算 + Parquet 存储 + 历史回填 + DB 回写。
  - 入场：T 日榜单 → T+1 起找首个可买日（开盘未涨停、非停牌）；涨停价按 pre_close × (1+幅度) 四舍五入到分，幅度区分主板 10%、ST 5%、创业板/科创板 20%、北交所 30%。
  - 一字板/停牌逐日顺延，最多 `max_defer_days=10`；超过仍不可买记 `unbuyable`。
  - 持有窗 N∈{1,5,10,20}：入场日开盘 → 第 N 个交易日收盘（N=1 即当日开盘到收盘）；窗口未走完记 `pending`。
  - 收益使用 qfq 价（缺失时回落原始价）；基准取 000300 同窗口开盘→收盘；`excess = 个股累计收益 − 基准累计收益`，`hit = excess > 0`，状态 `hit`/`miss`。
- 存储：`data/hit_tracking/strategy_id=<id>/year=<YYYY>/part.parquet`；按 (策略, 榜单日, 代码, 持有窗) 覆盖合并，原子写，重跑幂等。
- 回填：`backfill_hit_tracking(conn, data_dir, strategy_id=..., start=..., end=...)` → 读 `strategy_signal` → 本地日线 + 复权 → 计算 → Parquet → 回写 `strategy_signal` 的 `entry_date/entry_price/entry_deferred_days/hit_summary/hit_updated_at`；调用方 commit。
- 查询：`hit_rate_timeseries`（策略×榜单日×持有窗的 n/hits/hit_rate/avg_excess）与 `hit_rate_summary`（策略×持有窗汇总，含 pending/unbuyable 计数）。
- 基准日线：新增 `scripts/ingest_index_daily.py`（默认 000300.SH，2007-01-01 至今），复用 `quant.data.index_members.ingest_index_daily`；本地缺基准时回填抛明确错误。
- Schema：`scripts/bootstrap_db.sql` 为 `strategy_signal` 增列 `entry_date/entry_price/entry_deferred_days/hit_summary/hit_updated_at`（`IF NOT EXISTS`，已应用到本地 PG）。
- 测试：`tests/test_ticket22.py` 25 项通过——四持有窗与基准超额、hit/miss、复权价口径、一字板/停牌/ST 5%/创业板 20%/北交所 30% 顺延、超时 unbuyable、窗口不足 pending、空榜单、Parquet 幂等/跨年分区/日期过滤、胜率时序与汇总（忽略 pending）、DB 回写参数与 `get_signal_hits` 读取、端到端回填与重复执行一致、缺基准报错。全量 332 通过。
- 生产回填需先入库全市场日线、000300 指数日线与已生成的历史榜单；接口均已就绪。
