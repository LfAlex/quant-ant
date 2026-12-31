# 96: 指数成分与行业分类 as-of 核验补齐

**What to build:** 确认并补齐历史时点的指数成分与行业分类解析：任何按指数取股票池、按行业中性化或暴露计算的地方都不得使用当前成分回填历史。

**Blocked by:** 92

**Status:** done（2026-12-12）
**Triage:** done

## 背景

- CSI300 成分已有按月 `snap_date` 的 Parquet 快照与 `load_members_asof`（`quant/data/index_members.py:35-43,265-277`），锚点已用（`quant/backtest/anchor.py:566-573`）。
- 申万行业有 `sw_industry_map.effective_date`，回测用 `merge_asof` 回溯（`quant/backtest/backend.py:1401-1440`），概念按 `snap_date` as-of。
- 缺口在默认股票池：`_backtest_symbols` 取“上市日期 <= end 且退市日期 > start”的全市场（`backend.py:485-513`），不是指数成分；需要明确哪些配置走指数池，并保证走指数池时按 as-of 取。

## 改动点

1. 股票池解析增加 `universe_source` 元数据（all / index / explicit），指数池必须走 `load_members_asof`；缺对应 `snap_date` 时拒绝回测，不退化到当前成分。
2. 行业中性化、行业暴露、风险模型统一走 as-of 行业映射；禁止直接读最新 `sw_industry_map`。
3. 快照记录股票池来源、成分快照日期、行业分类版本。
4. 增加一致性检查：历史区间内任一交易日若用了未来成分/行业，测试直接失败。
5. 默认全市场池保留（按上市/退市过滤已避免退市幸存者偏差），但报告写明不是指数成分池。

## 验收

- [x] 用历史某日回测 CSI300 池，得到的成分与当前成分不同，且与月度快照一致
- [x] 行业中性化在行业改版前后取到不同映射
- [x] 缺成分快照时回测明确报错，不静默用当前成分
- [x] 快照记录 `universe_source`、成分日期、行业版本
- [x] `test_index_members_asof` / 行业 as-of 测试通过

## 验收记录（2026-12-12）

- 股票池解析：`backtest_inputs` 新增 `universe_index`；显式 `symbols` 记为 `explicit`，未指定记为 `all`，指数池记为 `index`。指数池固定取**回测起始日之前最近一期** `load_members_asof(start)` 快照，缺快照抛错拒绝，不回退当前成分或全市场。
- 行业 as-of：`_industry_panel` 继续按 `effective_date` 向后 `merge_asof`，并新增未来生效日期硬校验；组合优化/行业中性化沿用 `meta.industry`，不直接读最新映射。
- 快照留痕：回测参数记录 `universe_source`、`universe_label`、`index_code`、`member_snap_date`、`universe_size`、`industry_version`；结果 JSON 同步写 `universe`。全市场默认标注“按上市/退市过滤，非指数成分”。
- API：`BacktestRunRequest`/批量请求新增 `universe_index`（如 `000300.SH`），与 `symbols`、`all_market` 互斥；任务定义与批量回测可透传。
- 测试：新增 `tests/test_asof_universe_industry.py` 7 项（as-of 成分、缺快照拒绝、explicit/all 来源、行业改版切换、参数留痕、执行链落库、请求互斥）。全量 Python 测试 2208 passed。
- 真实数据核验：本地 22 期 CSI300 快照；2025-01-27 与 2026-10-30 各 300 只，交集 262、各自独有 38，证明不是当前成分回填。`600739.SH` 行业自 2026-11-23 由“医药生物”切到“非银金融”，`_industry_panel` 在 2026-11-20/11-24 分别返回旧/新映射；`industry_version=2026-11-23`。
- 说明：当前指数池使用单一 as-of 起始日成分（避免逐日成分变化带来的幸存者/前视问题）；逐调仓月动态成分由锚点链路（票 55）负责。

## 延后说明

- 行业分类改版视为新版本，不重写历史（与票 122 风险模型版本共用原则）。
