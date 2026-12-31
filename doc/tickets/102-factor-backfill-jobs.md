# 102: 因子值物化清单与历史回填作业

**What to build:** 新因子版本发布后，为其重算协议起点至今的完整历史值；旧版本值一个字节不动，进度可见、可分片、可续跑，覆盖率不足禁止发布。

**Blocked by:** 101

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计 7.6、落地 4.12：

- 算法/参数/预处理变化 = 新版本，必须重算完整历史；
- 上游数据修订 = 同版本漂移，不覆盖，报 `FACTOR_VALUES_DRIFT`；
- 回填未覆盖协议起点前，该版本不得发布；
- 全市场 8 年单因子 5–60 分钟，必须独立队列、并发 1、夜间窗口、可暂停。

## 改动点

1. `quant/factor/values.py`：
   - `factor_value_manifest`：按 `(factor_name, version, trade_date)` 记录产物 URI、行数、output_hash；
   - `factor_backfill_job`：按年/季分片，幂等 upsert，断点续跑，暂停/取消；
   - 目录按版本隔离，禁止复用旧版本目录。
2. 回测与发布统一从 manifest 读物化值，不再现算。
3. 覆盖率报告：协议区间缺哪些交易日、覆盖率；覆盖率门禁接发布检查。
4. 同 `(name, version, date)` 二次写入不同哈希时拒绝并报 `FACTOR_VALUE_EXISTS` / `FACTOR_VALUES_DRIFT`。
5. 回填任务独立并发与资源上限，不与日终管线共享配额。

## 验收

- [x] 新版本回填后旧版本同日值哈希不变，两份并存
- [x] 回填中断后可从断点续跑，重跑分片幂等
- [x] 覆盖率报告准确列出缺失交易日
- [x] 回填未覆盖协议起点时该版本被拒绝发布（`BACKFILL_INCOMPLETE`）
- [x] 手工改动上游数据后重跑，报漂移而不是覆盖
- [x] 回填运行中不可重复发起（`BACKFILL_RUNNING`）
- [x] 相关测试与 `ruff check` 通过

## 验收记录（2026-12-12）

- 新模块 `quant/factor/values.py`：
  - 布局 `data/factor_values/{factor}/v{version}/{year}/{date}.parquet`，路径强制带版本，禁止复用旧目录；`materialize` 原子写盘并 upsert `factor_value_manifest`。
  - `output_hash` 为规范化 JSON（交易日 + 按 symbol 排序的 `float.hex()` 值）的 sha256；同 hash 幂等，不同 hash 将清单标 `drift`、保留旧文件并按 `FACTOR_VALUES_DRIFT` 抛错；已处于 drift 的格子再次写入不同值报 `FACTOR_VALUE_EXISTS`。
  - `read_panel` 只读 `ready` 清单并按 `date×symbol` 返回；`coverage` 以 `trade_calendar` 开市日为基准列出缺失日与覆盖率，`require_full_coverage` 不足时抛 `BACKFILL_INCOMPLETE`。
  - `start_backfill` 校验版本存在且为 `staging`/`active`、区间在协议范围（2007-01-01～today）内、同因子版本无重叠在途作业（`BACKFILL_RUNNING`）；同区间已 done 幂等返回，failed/cancelled 重置后复用。
  - `run_backfill` 按“年→季→交易日”分片，逐日物化并更新 `progress_done`，每片提交；`running` 态按清单断点续跑，`queued` 零进度视为显式重跑（全量重算以发现漂移）；漂移时作业置 `failed` 并抛出。
  - 并发上限 1：已有其他 `running` 作业时拒绝启动；`pause_backfill`/`resume_backfill`/`cancel_backfill` 支持暂停、恢复与取消，worker 在分片边界检查状态。
  - `TASK_KINDS` 增加 `factor_backfill`；`start_backfill` 接受调用方预建的 `task_id`，便于票 111 的 API 接入。
- 测试：新增 `tests/test_factor_values.py` 8 项，覆盖新旧版本并存与目录隔离、幂等与漂移不覆盖、作业守卫、断点续跑与重跑幂等、漂移置 failed、覆盖率与发布门禁、并发上限、暂停/恢复/取消；相关 `test_task_center/ticket23/ticket15` 112 项通过，`ruff check` 与 `ruff format --check` 通过；全量 Python 测试 2252 passed。

## 延后说明

- 回测/发布“只读 manifest、不现算”需要策略到因子版本的解析（票 103）与发布事务（票 110）落地；本票先提供 `read_panel` 与覆盖门禁。
- 回填任务的 API、调度与夜间窗口在票 111/117 接入；本票的 worker 只暴露 `run_backfill`，由独立进程调用，不与日终管线共享并发配额。
