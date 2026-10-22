# 任务票索引（M0–M3）

Tracer-bullet 任务票：每张是一个端到端可验证的垂直切片、定位为单个 AI 会话可完成。编号即依赖序——每票 Blocked by 引用的票号均小于自身编号。

- 模板与规则：`What to build`（行为而非实现）/ `Blocked by` / `Status` / 验收 checkbox
- 开工规则（frontier 法）：任何"阻塞票全部完成"的票即可开工；01 无阻塞，随时可开始
- 需求与规格来源：`../量化需求-v5.md`、`../量化系统技术方案详细设计.md`（各票内引用其章节号）

## M0 数据基建

| # | 票 | 阻塞于 |
|---|---|---|
| 01 | [工程骨架与工具链](01-project-skeleton.md) | — |
| 02 | [PG schema + 市场规则 + 交易日历](02-pg-schema-rules-calendar.md) | 01 |
| 03 | [Ingestion 骨架 + AkShare 原始日线](03-ingestion-akshare-daily.md) | 02 |
| 04 | [baostock 补源 + 双源切换 + 交叉校验](04-baostock-fallback-crosscheck.md) | 03 |
| 05 | [复权引擎（事件→qfq/hfq）](05-adjust-engine.md) | 04 |
| 06 | [QueryAdapter 统一读库](06-query-adapter.md) | 05 |
| 07 | [财务 PIT + 估值 + 申万行业](07-financials-pit-valuation-industry.md) | 06 |
| 08 | [另类与状态数据](08-alt-status-data.md) | 04 |
| 09 | [全量回溯 2007→今 + M0 验收](09-backfill-2007-m0-acceptance.md) | 07, 08 |

## M1 因子引擎

| # | 票 | 阻塞于 |
|---|---|---|
| 10 | [FactorEngine 抽象 + 函数式注册](10-factor-engine-registry.md) | 06 |
| 11 | [预处理流水线](11-preprocess-pipeline.md) | 07, 10 |
| 12 | [量价技术因子 ×5](12-tech-factors.md) | 11 |
| 13 | [基本面/资金/另类因子 ×7](13-fundamental-capital-alt-factors.md) | 08, 12 |
| 14 | [因子诊断（IC/分层/衰减/参数高原）](14-factor-diagnostics.md) | 09, 13 |
| 15 | [版本血缘 + 历史重放](15-lineage-replay.md) | 13 |

## M2 回测引擎

| # | 票 | 阻塞于 |
|---|---|---|
| 16 | [撮合器 + 账户 + 费用](16-matcher-account-fees.md) | 06 |
| 17 | [事件循环引擎 + 绩效](17-backtest-engine-perf.md) | 16 |
| 18 | [ConfigurableStrategy + 出厂 3 配置](18-configurable-strategy.md) | 13, 15 |
| 19 | [300 等权锚点回测（可信 gate）](19-anchor-300.md) | 09, 17 |
| 20 | [rqalpha 语义对照器](20-rqalpha-parity.md) | 17 |
| 21 | [验证九条 + 三配置报告（M2 验收）](21-validation-nine-m2.md) | 18, 19, 20 |

## M3 闭环 + UI

| # | 票 | 阻塞于 |
|---|---|---|
| 22 | [事后胜率追踪（U1）](22-hit-tracking.md) | 18 |
| 23 | [日终主链路 8 步编排（幂等）](23-daily-pipeline.md) | 21, 22 |
| 24 | [APScheduler 常驻调度](24-scheduler.md) | 23 |
| 25 | [FastAPI 全端点](25-fastapi.md) | 14, 23 |
| 26 | [前端五页面（M3 验收）](26-web-ui.md) | 25 |

## 里程碑验收映射

| 里程碑 | 验收票 |
|---|---|
| M0 数据对账 | 09 |
| M1 因子可算+可重放 | 14, 15 |
| M2 回测可信 | 21 |
| M3 闭环演示 | 26 |

## 并行轨道（06 之后）

数据轨 07→08→09 ∥ 因子轨 10→11→12→13 ∥ 回测轨 16→17，三轨互不阻塞，在 21 汇合。

## 范围边界

仅覆盖 M0–M3（MVP）。P2 及以后有决策门（Gate-P2~P5），未过门不拆票，见 `../量化系统迭代需求-v1.md`。
