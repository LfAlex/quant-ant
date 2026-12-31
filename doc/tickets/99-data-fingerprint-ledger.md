# 99: 数据指纹台账与日终写入

**What to build:** 每个交易日记录各数据域的内容指纹，供快照引用与数据修订判定；日线是 Parquet 覆盖写、无 append-only 台账，指纹是 `data_revised` / `reproducibility_broken` 的唯一依据。

**Blocked by:** 92

**Status:** done（2026-12-12）
**Triage:** done

## 背景

- 日线 Parquet 按日期 merge 后 `keep="last"` 原子替换（`quant/data/store.py:163-187`），历史日期会被静默修订；`backtest_run` 不存数据哈希（`quant/backtest/store.py:27-37`）。
- 设计文档 7.3 要求“每日记录数据指纹；漂移但可加载标记 `data_revised`，差异超容忍度标记 `reproducibility_broken` 并取消发布资格”。
- 调查结论：行情/财务不是 append-only，因此快照只能引用指纹，不能假装存在不可变数据副本。

## 改动点

1. 表 `data_fingerprint(fingerprint_date, scope, content_hash, row_count, detail, created_at)`，主键 `(fingerprint_date, scope)`。
2. 日终数据任务在写盘后计算并 upsert 指纹，scope 至少覆盖：`daily_bars`、`daily_valuation`、`financial_report`、`corporate_event`、`index_members`、`sw_industry`、`trading_calendar`。
3. 首次运行建立基线（从当前数据算全量指纹并回填最近 N 年）；之后每日追加。
4. 指纹漂移检测：同 scope 同日哈希变化时标记 `data_revised`，记录变化行数与差异摘要；不覆盖旧指纹行，写修订记录。
5. 提供 `fingerprint_range(scope, start, end)` 返回区间哈希清单，供快照引用。

## 验收

- [x] 日终任务跑完后各 scope 有当日指纹，重复跑结果稳定
- [x] 手工改动一根日线后重跑，日报出 `data_revised` 与行数差异，旧指纹仍在
- [x] 快照可拿到区间指纹清单；缺任一交易日指纹时明确报缺
- [x] 首跑基线覆盖协议起点
- [x] 指纹计算失败不阻断日终主任务，但记 degraded 并告警
- [x] `ruff check` 与相关测试通过

## 验收记录（2026-12-12）

- 新模块 `quant/data/fingerprint.py`：`FINGERPRINT_SCOPES` 覆盖 `daily_bars`、`daily_valuation`、`financial_report`、`corporate_event`、`index_members`、`sw_industry`、`trading_calendar`；日线按年分区用 pyarrow dataset 一次读入后按日期分组，SQL 域用 `hashtextextended` 在库内逐行哈希再按日期聚合，统一 `sha256(hashsum,row_count)`。
- 表结构：`data_fingerprint` 沿用票 92；新增 `data_fingerprint_revision` 保存旧哈希、旧行数、新哈希、行数差与 detail。主表冲突时更新最新指纹，旧值只能在修订台账追溯（迁移 `scripts/migrate_data_fingerprint_20261212.sql`，bootstrap 同步）。
- 基线：scope 首次无任何指纹时从协议起点 2007-01-01 回填到当前窗口末；真实库首跑 33,922 条，覆盖 2007-01-04～2026-12-11 共 4,846 个交易日（2007-01-01～03 非交易日），耗时约 25 秒；重跑窗口无修订。
- 修订：同日同 scope 哈希变化写 `data_fingerprint_revision` 与 `row_delta`，任务 payload 顶层输出 `data_revised` 列表；日线改一根 bar 重跑测试验证旧哈希仍在修订表。
- 区间：`fingerprint_range(scope,start,end)` 以 `trade_calendar` 开市日为基准，缺任一日抛 `FingerprintGapError` 并列出缺失日期。
- 日终：`execute_daily_ingest` 在指数刷新后调用 `_record_fingerprints`；表未迁移时跳过，计算异常只写 `status=degraded` 与 warning 日志，不改变同步成功/失败结论。
- 测试：新增 `tests/test_data_fingerprint.py` 6 项，覆盖全 scope 稳定写入、日线修订与旧哈希留存、区间缺口、首跑基线、任务入口与失败降级；相关 116 项通过；全量 Python 测试 2231 passed。

## 延后说明

- 不做 Parquet 内容寻址副本；若未来要求字节级重放，另立快照存储票。
- 日终只重算同步窗口（日线默认回补 30 天）；早于窗口的历史修订需显式调用 `update_fingerprints` 重算，后续由快照/回放票接入调度。
