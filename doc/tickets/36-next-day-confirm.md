# 36: 次日确认规则层

**What to build:** 新表 `next_day_confirm`（trade_date, strategy_id, symbol, candidate_reason, conditions JSON, stats JSON, realized JSON）。基于历史形态状态 → 次日收益分布统计，生成条件表（open_gap_range、money_rate、intraday_confirm 等）；次日收盘后回填条件是否兑现及收益。流水线新增 confirm 步骤；API `GET /api/confirm/{date}`；前端榜单页展示确认条件。

**Blocked by:** 35

**Status:** done

- [x] 条件参数全部来自回测统计并附样本量 n
- [x] 连续 30 个交易日可生成 + 回填（模拟/真实数据）
- [x] 打板/短线配置未配置确认规则时校验失败
- [x] API 返回条件表与历史条件胜率
- [x] 单测：条件生成→次日回填→命中率计算

**执行备注：** 条件表只描述"确认/放弃"，不产生下单指令。

## 实现

| 层 | 文件 | 说明 |
| --- | --- | --- |
| DDL | `scripts/bootstrap_db.sql` | `next_day_confirm(trade_date, strategy_id, symbol, candidate_reason, conditions, stats, realized)`，主键三列，索引 `(strategy_id, trade_date)` |
| 配置 | `quant/strategy/config.py` | `ConfirmRules`（跳空/量比区间、最小样本、胜率下限、回看天数、盘中确认）；`style=short_term` 必须配 `confirm`，否则校验失败 |
| 出厂配置 | `quant/strategy/factory.py` | 涨停洗盘 / 趋势跌停反包 / RPS 动量突破 标记 `short_term` 并带确认规则；其余 5 个保持 swing |
| 统计/回填 | `quant/strategy/confirm.py` | 历史候选 × 日线 → 次日跳空/量比/收益；跳空分位 × 量比分位网格搜索，按 `(胜率, 样本数, -区间宽度)` 择优，附 `sample_n / history_n / base_hit_rate / lift` |
| 流水线 | `quant/pipeline/daily.py` → `backend.py` | 第 7 步 `confirm`（软失败），命中跟踪顺延为第 8 步、交付第 9 步 |
| API | `quant/api/app.py` | `GET /api/confirm/{trade_date}?strategy_id=`，返回条件表 + `summary`（候选/回填/确认/命中/条件胜率/分策略） |
| 前端 | `web/src/pages/SignalsPage.jsx` | 榜单页新增"次日确认"列（待确认/确认/放弃 + 次日收益）与"次日条件胜率"卡片 |
| 运维 | `scripts/backfill_confirm.py` | 按交易日生成 + 回填；`--warmup-days`（默认 30）预热信号，避免前 N 日样本不足 |

## 验收证据（真实数据）

- 区间：2026-09-10 ~ 2026-10-29，`trade_calendar` 计 30 个交易日；预热 2026-07-30 ~ 2026-09-09。
- 报告：`data/reports/ticket36/confirm_backfill.json`
  - `trading_days=30`、`days_processed=30`、`failures={}`；RPS 动量突破 30 天持续生成（无 `skipped`），26 天有候选（其余日无信号）。
  - 覆盖：候选 73、已回填 73、通过条件 30、条件命中 28，条件胜率 **0.9333**；回填依据 `next_return > 0`。
  - 最后一日 2026-10-29 由 2026-10-30 收盘回填：候选 5、通过 1、命中 1。
- API 实测：`GET /api/confirm/2026-10-29` 返回 5 条（000333.SZ 等），条件为 `open_gap_range=[-0.0117, 0.0015]`、`money_rate_min=0.5673`，`summary.condition_hit_rate=1.0`（末日样本）；空日期返回 200 + 零值 summary。
- 单测：`tests/test_ticket36.py` 10 项，覆盖校验失败、网格统计、次日结果、模拟 30 日生成+回填、幂等 upsert、API 与 payload 汇总。

## 数据限制

- 涨停洗盘 / 趋势跌停反包 在 2026-07-30 ~ 2026-10-30 全区间 **0 信号**（`limit_shakeout` 该窗口无正值、`limit_down_reversal` 分区稀疏），因此确认表只有 RPS 有真实行；其条件层能力由单测的确定性 30 日模拟覆盖。
- 网格当前可选出较窄跳空区间（如 -1.17% ~ +0.15%），导致"确认"比例偏低（30/73）；后续可在置信区间宽度上加惩罚项。
