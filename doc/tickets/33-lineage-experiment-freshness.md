# 33: 血缘/重放/修正接入 + experiment_log + 数据新鲜度告警

**What to build:** 流水线每次运行写 `pipeline_run` 与 `experiment_log`（参数、数据快照日、代码版本、结果摘要）；回测完成写 experiment_log。新增 API：`GET /api/lineage/{strategy_id}`、`POST /api/replay`、`GET /api/corrections`。新增 `quant/pipeline/freshness.py`：收盘后 1 小时检查当日日线/因子/榜单是否更新，未更新走 notify 告警。

**Blocked by:** 31

**Status:** done

- [x] 流水线与回测均产生 experiment_log 记录
- [x] lineage/replay/correction API 有契约测试
- [x] 新鲜度检查在缺失数据时返回 fail 并触发通知接口（不真实发消息）
- [x] 流水线重复运行不重复写 experiment_log（按 run_key 去重）
- [x] 前端至少展示血缘入口（策略页/回测页）

**执行备注：** 复用 `quant/lineage.py`、`replay.py`、`data_correction.py`；不改其算法。

## 交付

- `scripts/bootstrap_db.sql`：`experiment_log` 增加 `run_key` 与唯一索引（含既有库幂等 `ALTER`）。
- `quant/experiment.py`：`record_experiment`（`ON CONFLICT (run_key)`）、`record_pipeline_experiment`、`record_backtest_experiment`、`list_experiments`、`PgExperimentStore`。
- `quant/pipeline/daily.py`：`DailyPipeline` 注入 `experiment_store`（有 `conn` 时默认 PG），运行收尾登记，失败不影响链路。
- `quant/api/repository.py`：回测收尾登记 experiment_log；新增 `lineage` / `replay_lineage` / `corrections`；`_assess_replay` 按版本与哈希给出一致性结论。
- `quant/api/app.py` + `schemas.py`：`GET /api/lineage/{strategy_id}`、`POST /api/replay`、`GET /api/corrections`。
- `quant/pipeline/freshness.py`：日线覆盖率 / 因子分区 / 榜单三项检查 + 收盘后 1 小时窗口 + `alert_freshness`（notify 接口）。
- `scripts/check_freshness.py`：最近交易日检查、可选 `--notify` 钉钉告警；窗口外退 2、未通过退 1。
- `quant/pipeline/backend.py`：因子步骤写 `factor_lineage`（输入快照哈希 + 输出哈希），重跑幂等；`quant/lineage.py` 写入改为 upsert。
- `quant/core/version.py`：`code_version()` 从 `m2_cli` 抽出，experiment_log 与 M2 报告共用。
- 前端 `web/src/components/LineageModal.jsx`：策略页/回测报告卡片「血缘/重放」入口，展示快照日、因子血缘、修正记录并触发重放校验。
- `tests/test_ticket33.py`：17 条（experiment_log 幂等/字段、API 契约与校验、重放一致性判定、新鲜度三项与告警窗口）。

## 验收记录（2026-10-31）

- 全量测试：`455 passed`（含新增 17 条）。
- 真实库迁移：`experiment_log` 列 `id, exp_type, payload, metrics, created_at, run_key`，唯一索引 `uq_experiment_log_run_key` 已建。
- experiment_log 幂等：同一 `pipeline:2026-10-30:2026-10-30` 连续登记两次返回同一 id、表内仅 1 行（事务回滚验证，未污染）。
- 真实 API：`GET /api/lineage/3` 200（多因子综合v1，5 个因子血缘位置）；`GET /api/corrections` 200（当前 0 条）；`POST /api/replay` 200，`consistent=false` 并逐项列出缺失因子血缘（历史因子未记录血缘，不伪造一致）。
- 真实新鲜度：2026-10-30 日线 50/50 覆盖通过；因子 0/13、榜单 0/4 未更新 → fail；因当前已过 16:00 窗口，CLI 退出码 1，配 `--notify` 时走 notify 接口。
- 前端 `npm run build` 通过。

## 2026-11-02 补记：新鲜度加「历史厚度」门禁 + 榜单口径纠偏

起因见票 51：因子只有 1 个分区和连续算了三周的因子，在「当日有没有文件」这一项里完全同形；`signals` 项又按全部 active 配置（含同名 v1/v2）算期望清单，天天误报漏榜。

- `quant/pipeline/freshness.py::factor_history(data_dir, names)` → `{name: (首日, 末日, 交易日数)}`，只数分区、不读值，成本可忽略。
- `check_factors(..., min_history_days=N)`：`N=0`（默认）只报告不卡；`N>0` 时把薄因子计入失败，detail 固定列出「历史最薄」的三个与 `<N 天` 的计数——当日齐备不再等于历史可用。
- `scripts/check_freshness.py`：新增 `--min-history-days`。
- `_active_strategy_ids` 改为「同名只取最新 active 版本」（与 `backend._active_configs()` 同口径），期望清单从 22 个配置回到 9 个策略。
- `check_signals` 认当日 `pipeline_run` 的 publish 明细：跑通但过滤后 0 条 ≠ 漏跑。两条查询收在同一个 `with conn.cursor()` 内（单标的超时用 SIGALRM 打断，跨块会让游标在 fetch 期间被关闭）。

真实库实测（修复后）：

| 命令 | 结果 |
|---|---|
| `--date 2026-10-30 --min-history-days 250` | `daily` 5,569/5,579（99.8%）通过；`factors` 24 个当日齐备但「历史 <250 天的有 9 个」→ fail；`signals` 9 个策略齐备、其中 3 个榜单为空（publish 记录 0 条）→ 通过 |
| `--date 2026-10-29 --min-history-days 250` | `daily` 5,568/5,579 通过；`factors` 缺 3/24：`leader_rank sector_strength turnover_agg`（三者只有 10-30 一个分区）→ fail；`signals` 缺 8/9：`[2,14,15,16,17,18,23,24]` → fail（主链路只跑过 10-30，10-29 确实没榜，属正确告警） |

- 测试：`tests/test_ticket33.py` 新增 `test_factor_history_exposes_thin_backfill`、`test_zero_signal_strategy_backed_by_publish_counts_as_fresh`、`test_active_strategy_ids_use_latest_version_per_name`；全文件 **20 项通过**。
- 已知不足（留给票 51 验收条件 3）：`min_history_days` 对**全市场截面因子**与**事件类因子**（`limit_pool` 15 天、`margin` 20 天、`concept_member` 单快照派生的 `leader_rank/sector_strength/turnover_agg`）用同一门槛，后者受上游保留期限制，短期内必然常亮；当前只能靠「调低门槛 + 看 detail 名单」人工分辨，没有按类别分档。
