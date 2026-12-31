# 93: 制度参数时间表接入撮合与费用

**What to build:** 把费率、印花税、最小佣金、手数、涨跌幅与 ST 规则从常数改为按 `(board, date)` 查 `market_rule_version`，让跨制度区间的回测不再用同一组常数。

**Blocked by:** 92

**Status:** done（2026-12-12）
**Triage:** done

## 背景

现状全部硬编码：

- `quant/backtest/strategy_runner.py:120-128` 的费用、滑点、参与率、冲击参数；`:237` 的最小佣金 5 元。
- `quant/backtest/strategy_runner.py:68,196-206` 只按代码前缀定 20%/30% 涨跌幅，没有日期切换。
- `quant/fees.py:155-198` 是内存构表。
- `market_rule` 表存在且有种子（`scripts/bootstrap_db.sql:32-41,598-611`），但没有任何 Python 代码 SELECT 它。

制度变更例子：印花税 2023-08-28 起减半；创业板 2020-08-24 起涨跌幅 20%；北交所 2021-11-15 开市即 30%。

## 改动点

1. `market_rule_version` 落种子：一条 `effective_from` 版本的完整参数（印花税、过户费、佣金下限、手数、主板/创业板/科创板/北交所涨跌幅、ST 涨跌幅、参与率上限、冲击系数）。
2. 新增统一入口 `resolve_rule(board, date)`（放在 `quant/backtest/market_rules.py`，费用函数复用），查 `market_rule_version` 中 `effective_from <= date` 的最新一条。
3. 撮合、费用、涨跌停判定、最小佣金全部改为查表；`BacktestParams.fee` 降级为乘子且仅允许 `>= 1.0`。
4. 快照缺 `market_rule_version` 时回测拒绝启动，返回 `RULE_SET_MISSING`。
5. 制度参数版本进入回测血缘与协议快照。

## 验收

- [x] 同一策略在 2023-08-25 与 2023-08-28 各跑一段，费用差额与印花税减半一致
- [x] 创业板 2020-08-21 与 2020-08-24 的涨跌幅判定不同（10% vs 20%）
- [x] 北交所标的按 30% 判定，主板/科创板不受影响
- [x] 最小佣金 5 元在低金额成交上仍生效，但随版本可配
- [x] 缺版本时回测返回 `RULE_SET_MISSING`，不静默用默认常数
- [x] `test_market_rule` 通过；现有回测测试全绿

## 验收记录（2026-12-12）

- `scripts/migrate_market_rule_20261212.sql` 已落本地库：新增佣金率、参与率上限、冲击系数/上限、首日不限价 5 列，写入 6 个板块 21 条时间线；`bootstrap_db.sql` 同步。
- `scripts/migrate_backtest_fee_semantics.py` 把 63 条存量策略的 `fee` 从 `0.0003` 迁为乘子 `1.0`、`config_schema_version=2` 并重算 `config_hash` 与 `lineage->config_hash`；11 条 `strategy_backtest` 任务定义同步迁移。重复执行为空操作。
- `resolve_rule(board, date)` / `load_rule_book` 落在 `quant/backtest/market_rules.py`；撮合、费用、涨跌停、最小佣金全部按表解析，缺失抛 `RULE_SET_MISSING`。
- 回测运行参数新增 `rule_set_hash`（时间线内容哈希），进入 `params` 血缘；前端策略页与工坊的佣金输入改为「佣金乘子」，默认 1.0、范围 1–10，印花税输入移除。
- 测试：`tests/test_market_rule.py` 10 项覆盖印花税切换、创业板/北交所/ST 涨跌幅、最小佣金、乘子、缺版本、板块识别与哈希；全量 Python 2184 项、前端 387 项通过。
- 浏览器验证：重启 API 后策略列表恢复，已保存策略显示「佣金乘子 1.0」且不再显示印花税输入。

## 延后说明

- 制度参数的历史全量回补与基准锚点重跑由票 94 的双跑报告统一执行，本票只保证查表能力。
