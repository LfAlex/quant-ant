# 94: 回测与研究禁用前复权，统一切到后复权/PIT

**What to build:** 回测与因子研究只允许不复权或后复权（可再叠加复权因子），拒绝前复权；把锚点、命中追踪与回测取数从 qfq 切走，并给出一次旧口径与新口径的双跑对照报告。

**Blocked by:** 93

**Status:** done（2026-12-12）
**Triage:** done

## 背景

- 行情存原始价 + `corporate_event`，qfq/hfq 由 `AdjustmentEngine` 运行时计算（ADR 0002）。
- 回测当前加载 qfq：`quant/backtest/backend.py:947-975`，`to_qfq_bars` 覆盖 OHLC（`:1532-1543`）。
- 300 锚点硬依赖 qfq（`quant/backtest/anchor.py:11`），命中追踪默认 `adjust=True`。
- qfq 按“加载窗口的最后一根”为锚点，窗口一变结果就漂，是隐性未来函数。

## 改动点

1. `load_price(adjust=...)` / `AdjustmentEngine` 增加硬校验：`qfq` 直接抛 `ADJUST_MODE_FORBIDDEN`；回测与因子链路只接受 `raw`/`hfq`。
2. 回测取数与 `to_qfq_bars` 改为 `to_hfq_bars`（或 raw + 复权因子），锚点、`hit_tracking`、基准对齐同步切换。
3. 展示层不受影响：个股 K 线、详情页仍可请求 qfq，但只能走行情展示接口，不能进回测输入。
4. 双跑对照：选 300 等权锚点 + 3 个 active 策略，在同一区间分别用旧 qfq 与新口径跑，输出收益、回撤、换手、费用差异报告到 `data/reports/ticket94/`，逐项解释差异来源（分红、送转、窗口锚定）。
5. 报告结论写入配置备注/研究协议，后续回测一律新口径；不保留“按策略可选 qfq”的旁路。

## 验收

- [x] 回测/因子路径传入 `qfq` 必抛 `ADJUST_MODE_FORBIDDEN`，错误码透出到 API
- [x] 300 等权锚点在新口径下可跑通，结果与手工复算一致
- [x] 3 个 active 策略双跑报告生成，差异项有书面解释
- [x] `hit_tracking` 不再默认 qfq
- [x] 个股 K 线展示仍可选 qfq，且不流入回测
- [x] 现有回测/锚点测试按新口径更新并通过

## 延后说明

- “全部历史策略重跑”不在本票内，作为双跑报告之后的运维动作另行执行；本票只要求锚点与代表策略。


## 验收记录

- 全量 Python 测试 `2190 passed`；新增 `tests/test_adjust_mode.py` 6 项、`tests/test_backtest_symbol_scope.py` 的仓储层拒绝 qfq/记录 hfq 用例均通过。qfq 需显式 `allow_qfq`、研究路径只收 raw/hfq、`to_hfq_bars` 拒绝 qfq 列、锚点 hfq 与缩放 qfq 净值/相关性一致、回测 API 以 `ADJUST_MODE_FORBIDDEN` 拒绝 qfq。
- 前端 `vitest run` 51 个文件、387 项通过；浏览器实测：个股详情默认“前复权”可选且图表正常；登录会话内 POST `/api/backtest/run` 传 `adjust=qfq` 返回 422，detail 含 `ADJUST_MODE_FORBIDDEN: 回测禁用前复权(qfq)，请使用 hfq`。
- 回测取数切到 `to_hfq_bars`；锚点、`hit_tracking`、模拟组合、信号确认、因子库默认字段与全部因子实现改用 hfq；`bootstrap_factors` 已重刷因子元数据，库内不再有 qfq/前复权描述。
- 展示层回归：`stock_detail` 与个股 K 线接口保留 qfq，通过 `AdjustmentEngine(..., allow_qfq=True)` 单独放行；回测/组合页的买卖点图表改为 hfq，确保标记价格与回测成交同口径；回测传输层只接受 hfq，不提供逐策略旁路。（票 95 后回测成交价改用原始价+公司行动记账，回测页标记图随之改为 raw；模拟组合仍用 hfq。）
- 双跑报告：`data/reports/ticket94/report.md` / `dual_run.json`（2025-01-01 ~ 2026-12-11，CSI300 最新 300 只固定范围）：

| 对象 | 收益差 | 回撤差 | 换手差 | 费用差 |
| --- | ---: | ---: | ---: | ---: |
| 300 等权锚点 | 0.0000pp | 0.0000pp | 0.0000 | 0.00 |
| Sequoia-MaVolume | -0.0172pp | -0.0605pp | +0.2168 | +120.01 |
| 缠论三买 | -0.1031pp | -0.0407pp | +0.0195 | +8.68 |
| S10龙回头 | +0.3835pp | +0.3899pp | -0.0422 | -24.64 |

- 解释：同窗口 qfq/hfq 只差逐股票常数因子，分红/送转已被因子吸收，锚点（分数股、零费用）因此逐位一致；策略差异来自绝对价位不同导致的整手取整、换手、佣金与印花税。qfq 以窗口末根为锚，属于未来锚定；hfq 以样本首根为锚，窗口末端变化不改写已加载区间收益。
- 锚点相关性 0.9209 未过 0.95，但 qfq/hfq 完全相同，与复权口径无关；票 55 已归因为等权 vs 市值加权（同区间成分权重口径 0.9661）。本票未放宽 gate。
- 研究协议：后续回测/研究固定 hfq（或不复权 + 独立复权因子），研究快照记录复权方式；qfq 只用于展示。结论已写入 ADR 0002 后记。
