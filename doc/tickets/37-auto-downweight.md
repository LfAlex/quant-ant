# 37: 自动降权 + 因子生命周期

**What to build:** 新表 `factor_lifecycle_log`。月度任务读取因子 RankIC/IR 序列：连续 3 月 RankIC<0.02 或 IR<0.5 → 状态 `review` 且权重×0.5；连续 6 月不达标 → `retired` 并移出主配置。支持人工 pin（写理由，禁止自动改）。权重调整写入策略配置或因子权重表，并记录前后值。

**Blocked by:** 34（需要因子诊断数据）

**Status:** done

- [x] 构造失效因子演练：3 月→review×0.5，6 月→retired
- [x] 人工 pin 后自动任务跳过且日志留理由
- [x] 每次调整记录 before/after 与依据指标
- [x] API 可查询因子生命周期
- [x] 单测覆盖边界（恰好 0.02、缺失月份）

**执行备注：** 自动降权只影响权重，不删除因子实现。

## 实现

| 模块 | 内容 |
| --- | --- |
| `scripts/bootstrap_db.sql` | `factor_lifecycle_log`（唯一键 因子+日期+动作+策略）；`factor_registry.pinned/pin_reason` |
| `quant/factor/lifecycle.py` | 月度指标、阈值判定、权重调整、pin、落库与 API payload |
| `quant/factor/diagnostics.py` | `compute_ic` 统一 DatetimeIndex，兼容 `datetime.date` 面板 |
| `scripts/run_factor_lifecycle.py` | `run` / `drill` / `pin` / `unpin` 子命令 |
| `GET /api/factor-lifecycle` | 返回注册表状态 + 最近生命周期日志（可按因子过滤） |
| `tests/test_ticket37.py` | 22 个用例（本票验收时 18 个，2026-11-02 补记新增 4 个） |

规则细节：

- 严格小于阈值才算不达标（恰好 `RankIC=0.02` / `IR=0.5` 通过）；缺失月份中断连续计数。
- 连续 3 月 → `review`，权重 ×0.5；连续 6 月 → `retired` 并从最新版本策略配置移出。
- 降权/移除释放的权重按比例补偿给其余因子，保证配置权重和恒为 1.0；补偿单独记 `rebalance` 日志。
- 人工 pin 后自动任务只写 `skip` 日志，不改状态与权重；pin/unpin 必须填写理由。
- 状态只前进不自动恢复；`retired` 因子实现保留，仅退出自动权重。

## 验收证据（真实数据）

数据窗口 2025-10-08 ~ 2026-10-30，先用 `recompute_factors` 重算近 13 个月因子值（18 个因子有落盘）。

- 全量 dry-run（`data/reports/ticket37/lifecycle.json`）：13 个因子有有效月度 IC → 11 retire、1 review、1 hold；14 个因子因无近期因子值或无有效 IC 被跳过并注明原因。
- 真实落库（`--factors limit_shakeout limit_down_reversal`，`data/reports/ticket37/real_apply.json`）：
  - `limit_shakeout` 连续 7 月不达标 → `retired`；从「涨停洗盘」移除，`rps_120` 权重 0.3 → 1.0，生成 v3 配置（id=24）。
  - `limit_down_reversal` 连续 3 月不达标 → `review`；「趋势跌停反包」权重 0.6 → 0.3，`momentum_20` 0.4 → 0.7，生成 v4 配置（id=23）。
  - 日志逐条记录 `factor_name / action / strategy_id / old_weight → new_weight / 依据指标`。
- 人工 pin：`momentum_20` 写理由后，自动任务输出 `skip（连续 13 月不达标）` 并落 `pin`、`skip` 两条日志；随后 unpin 恢复自动判定（证据保留在日志中）。
- API 冒烟：`PgRepository.factor_lifecycle()` 返回 27 个因子状态与 9 条日志，`limit_shakeout` 状态 `retired`、`momentum_20` 的 pin 理由可查。
- 演练（`data/reports/ticket37/drill.json`）：3 月 `review` 权重 0.5→0.25（其余补偿 0.75），6 月 `retired` 移出后剩余因子权重 1.0。
- 测试：`tests/test_ticket37.py` 18 passed；全量 513 passed；ruff 全绿。

## 真实数据暴露并修复的问题

- 初版降权/退役只改单个因子，剩余权重和 < 1.0：退役调用 `StrategyConfig` 校验直接失败，降权则绕过校验写出 0.7 和 0.3 的非法配置。
  修复为「释放权重按比例再平衡 + 校验后保存」，并把已写坏的「趋势跌停反包」v3 标记 retired、重建合法 v4（修复日志已记录）。

## 数据限制

- 估值/财务类因子（`pe_ttm`、`pe_pct_3y`、`profit_yoy`）当前落盘截面仅 10~16 只股票，行情交集不足 3 只，无法形成有效 IC，被跳过。
- `volume_ratio_5`、`turnover_agg` 等因子未纳入本轮重算清单；`lhb_net`、`main_net_flow_5d`、`seal_quality` 无因子值落盘。
- 涨跌停事件类因子截面股票数极少（1~5 只），月度 IC 波动大（如 `limit_down_reversal` 的 ±0.45），判定结果仅作自动化演示，实盘需结合样本量门槛。

## 2026-11-02 补记：自动降权漏改硬过滤（僵尸引用）

票 51 审计中发现本票实现的一处真实缺陷：`adjust_strategy_weights` 只调整 `factors[].weight`，
从不检查 `filters.factor_min / factor_max` 对被流转因子的引用。

- 实测证据（`factor_registry` + `factor_lifecycle_log`，2026-10-31 04:57~05:00 自动写入）：
  `limit_down_reversal → review`、`limit_shakeout → retired`；而「趋势跌停反包」仍带
  `factor_min={limit_down_reversal: 1.0}`，「涨停洗盘」仍带 `factor_min={limit_shakeout: 1.0}`。
- 后果：主链路已停止计算这两个因子（`recompute_factors` 拒绝非 active 因子），硬过滤取的是
  **最后一次落盘的分区**，出榜结果不可解释——不是「没有标的通过」，而是「按过期数据通过」。

修复（`quant/factor/lifecycle.py`）：

| 函数 | 行为 |
| --- | --- |
| `_filter_ref_adjustments` | `retired` 因子的 `factor_min/factor_max` 引用一并摘掉，记 `remove_filter:<bound>` 调整明细，新配置的 `filters` 随之落库 |
| `_review_filter_refs` | `review`（只降权）不动过滤，但列出仍被引用的因子名 |
| `_apply_weight_changes` | 检测到僵尸引用时 `logger.warning` + 在 `changes` 里输出 `{"action": "stale_filter_ref", "refs": [...]}`，且**先于**「无调整则跳过」判断，纯降权也能报出来 |

`review` 不自动放宽过滤是有意为之：降权是指标说了算，放宽准入标准是策略作者的决定，不该由夜跑任务代劳。

- 测试：`tests/test_ticket37.py` **22 passed**（原 18 + 新增 4：retired 摘过滤、review 保留并告警、
  落库时 filters 生效、僵尸引用不生成新版本）。全量 `pytest` **848 passed**，ruff 全绿。

现场处置：「涨停洗盘」（11/19/24）与「趋势跌停反包」（12/20/23）**全部版本**转 `draft`。
只 draft 最新版本不够——`_active_configs()` 取「同名最新 **active** 版本」，老版本仍是 active 就会被选中。
active 策略 9 → 7，新鲜度 `signals` 项由「9 个策略当日齐备，其中 3 个榜单为空」变为
「7 个策略当日齐备，其中 2 个榜单为空」（剩余两个空榜归因见票 51 验收 6）。
