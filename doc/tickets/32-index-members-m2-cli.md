# 32: 指数成分月度快照 + M2 报告 CLI

**What to build:** `scripts/ingest_index_members.py`：按月用 baostock `query_hs300_stocks(date)` 抓 300 成分快照，落 `data/snapshots/index_members_000300.SH.parquet`（或既有存储），支持 `--start/--end`。`scripts/run_m2_validation.py`：加载真实数据，跑 300 等权锚点 + 验证九条 + 三配置报告，输出 `data/reports/m2_<date>.json`。

**Blocked by:** 31

**Status:** done

- [x] 月度快照覆盖指定区间，缺月可重跑补齐
- [x] 锚点回测可直接从快照读取历史成分
- [x] M2 CLI 一条命令产出锚点相关性、九条结论、配置对比
- [x] 数据不足时报告明确列出缺失项而非伪造成绩
- [x] 报告文件含数据快照日与代码版本

**执行备注：** 复用 `quant/backtest/anchor.py`、`validation.py`；不重复实现指标。

## 交付

- `scripts/ingest_index_members.py`：`monthly_snapshot_dates()` 取每月最后一个交易日（读 `trade_calendar`，无日历时退回自然月末并截断到 `--end`）；`ingest_monthly_snapshots()` 逐月抓取、已存在月份跳过（`--force` 重抓）、单月失败不阻塞并计入 `failed`；结束打印区间缺失月份；`--dry-run` 只列计划。
- `quant/backtest/m2_cli.py`：
  - `assess_data_readiness()` 检查成分快照（存在且起始不晚于回测开始）、基准窗口、各配置因子落盘值、300 成分日线覆盖、全市场日线覆盖，逐条写入 `missing`；
  - `run_m2_cli()` 就绪时用 `_load_long_prices → to_qfq_bars` 准备复权行情，跑 `run_anchor` + `anchor_gate_evidence` + `run_m2_validation`，产出锚点/九条/三配置对比；未就绪时只写 `status=insufficient_data` 与缺失清单；
  - 报告固定写 `data/reports/m2_<snapshot>.json`，含 `code_version`（git short sha，可回退 `QUANT_CODE_VERSION`）与 `data_snapshot_date`（成分快照日/基准最新日/因子最新日三者最大值）。
- `scripts/run_m2_validation.py`：`--start/--end/--data-dir/--output/--anchor-threshold/--quick/--json`；退出码 0=全部通过、1=报告齐全但验收未过、2=数据不足。
- `quant/pipeline/backend.py`：新增 `to_qfq_bars()`，`backtest_inputs()` 改为返回复权 OHLC（此前回测拿到的是未复权价）。
- 复权引擎修复（真实数据暴露）：`_factor_by_date()` 同日 `share_div + transfer` 现按股数求和后再折算（10送8转12 = 1/3），不再两事件连乘（1/1.8 × 1/2.2 ≈ 1/3.96）；比亚迪 2025-07-29 的 +32% 伪跳变随之消失。
- `tests/test_ticket32.py`：月度日期（交易日/自然月末/截断）、缺月检测、断点续跑与 `--force`、单月失败、就绪缺失清单、数据不足报告字段、完整编排 payload、锚点读取历史快照，共 9 项；`tests/test_ticket05.py` 增加同日送转合并回归 1 项。

## 真实验收（2026-10-30）

- 成分快照：`scripts.ingest_index_members --start 2025-01-01 --end 2026-10-31` 入库 22 期
  （2025-01-27 ~ 2026-10-30，每期 300 只，共 6,600 行 / 339 个唯一代码），缺失 0 个月；
  重跑同命令 22 期全部跳过。
- 基准：`scripts.ingest_index_daily --start 2007-01-01 --end 2026-10-31` 落盘 4,816 行。
- 成分日线：`scripts.ingest_daily_mp` 补齐 339 只，锚点窗口 142,394 行；
  除权除息事件 `scripts.ingest_events --source baostock` 入库 1,375 条（3 只无事件）。
- 真实锚点（2025-02-03 ~ 2026-10-30，21 次月度调仓）：
  **相关性 0.9313（阈值 0.95，未通过）**，成交 6,338 笔中 15 笔因停牌/涨跌停阻塞；
  分项：数据 0.00、复权 1.00（个股与基准日收益中位相关 0.40 触发启发式）、撮合 0.21；
  报告 `data/reports/anchor_real_2026-10-30.json`。相关性未过 gate 属真实结论，未做任何修饰。
  ⚠ 本条的「复权 1.00（主嫌疑）」已被票 55 证伪为启发式误报，归因与最新数字见下「票 55 归因后的修正」。
- M2 CLI（`--start 2025-02-01 --end 2026-10-31`）：
  `data/reports/m2_2026-10-30.json` 为 `insufficient_data`，缺失 2 项——
  `limit_up_status` 无落盘因子值（东财涨停池被墙）、全市场日线覆盖 6.0%（<90%，当前仅补齐 300 成分）。
  锚点覆盖率 1.0、基准最新日 2026-10-30、代码版本 `741fb85` 均写入报告。
- 全量测试 438 passed。

## 票 55 归因后的修正（2026-11-04）

本票的「真实验收」有三处需要按票 55 的实测结论重新读，原地不改写历史数字：

1. **锚点最新数字**（同区间 2025-02-03~2026-10-30，21 次月度调仓，行情宇宙已从 339 只补到 5,583 只、事件已回补）：

   | 权重口径 | 相关性 | gate 0.95 | 调仓 / 成交 / 阻塞 | 分项嫌疑 数据/复权/撮合 |
   |---|---|---|---|---|
   | `equal`（本票原口径） | **0.9312867021455342** | ✗ 未过 | 21 / 6,323 / 15（0.24%） | 0.00 / **0.00** / 0.21 |
   | `snapshot`（成分权重，市值代理） | **0.9661328110155781** | ✓ 通过 | 21 / 6,323 / 13（0.21%） | 0.00 / 0.00 / 1.00 |

   缺口 0.0348 由**权重口径**解释（等权组合 vs 市值加权指数），不是算错；复权项从当初的 1.00 降到 0.00，是因为那条「个股与基准日收益中位相关性」启发式被实测证明**无判别力**（338 只成分实测中位数 0.3952、p95 0.6041、max 0.6862，低于 0.70 的占比 **100%**——任何一份沪深300成分数据都会触发），已在 `quant/backtest/anchor.py` 降级为 notes。等权 0.93 量级是风格事实，票 19 的 0.95 单判据因此改为双判据（见票 19/票 55）。
2. **本票交付里没写的事实：`index_members.weight` 22 期 6,600 行全为 NULL**。schema 里有这一列（`quant/data/index_members.py` 按 `weight/权重` 别名取值），但成分快照是从 baostock `query_hs300_stocks(date)` 落的，该接口只返回代码与名称 ⇒ 权重恒为空；带官方权重的 AkShare `index_stock_cons_weight_csindex` 只给最新一期，补不了历史。所以「锚点回测可直接从快照读取历史成分」成立，可做与 000300 同口径的加权对照却没权重可用，只能退化成 `amount / turnover_rate` 的流通市值代理——代理只能算诊断跑，不能据此宣布 gate 达标（与快照最大错期 32 天、1 个快照零覆盖）。票 55 的判据修订建议 1 因此要求「优先中证官方权重，`weight` 全空即失败关闭而不是用代理蒙过」。
3. **事件 1,375 条是单源 baostock，不是双源**：`scripts/ingest_events --source auto` 是单源选择、且 `store_events` 的 `ON CONFLICT ... DO UPDATE` 让后写源覆盖先写源，实质上从不合并。票 55 用 baostock 官方前复权序列做独立对照，查出 2026-09/10 期中分红事件缺失（32 只成分里 7 只 qfq 日收益不一致，最差单日 1.9891%）；对 339 只成分回补 akshare 事件后写成 5,778 条（库内 akshare 5,804 / baostock 2），不一致降到 1 只，但锚点相关性只动 −4.7e-5 ⇒ **复权缺陷为真，且被证伪为 0.9313 的成因**。事件源合并与新鲜度门禁转 **票 58**。
