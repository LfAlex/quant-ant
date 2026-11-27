# 35: 涨停情绪因子包 + 技术形态三配置

**What to build:** 因子：`limit_up_state`（首板/2板/3板+）、`break_rate`（炸板率）、`seal_quality`（封单率/封板时长，字段缺失时降级）、`emotion_cycle`（涨停家数/连板高度五段：冰点-启动-发酵-高潮-退潮）、`rps_120`（120 日涨幅截面百分位）。出厂配置：涨停洗盘、趋势跌停反包、RPS 动量突破。打板报告强制字段 `fill_feasibility: unverified`。

**Blocked by:** 34

**Status:** done

- [x] 涨停状态机基于 limit_pool 历史，连板高度可复现
- [x] 情绪五段输出离散状态 + 分位，连续历史无空洞
- [x] rps_120 与 momentum_20 同族不同窗口，单因子 IC 可诊断
- [x] 三配置可回测，报告含"未验证成交可行性"标注
- [x] 情绪周期人工抽验 ≥90%（与已知极值对齐）

**执行备注：** 封单率字段若数据源缺失，因子输出 NaN 并写 metadata，不猜测。

- 因子：新增 `quant/factor/factors/sentiment.py`（`limit_up_state` / `break_rate` / `seal_quality` / `emotion_cycle`）、`technical_patterns.py`（`limit_shakeout` / `limit_down_reversal` / `rps_breakout`）、`rps.py`（`rps_120`）。8 个因子已通过 `scripts/bootstrap_factors.py` 注册。
- 涨停状态机：`limit_flags` 优先使用 `limit_pool`（zt 取 `consec_boards`，zb 记负高度），历史日期按板块涨跌停比例（主板 10%/ST 5%/创业板与科创板 20%/北交所 30%）从原始收盘价复现；`limit_up_state` 输出 1/2/3（首板/2 板/3 板+），未涨停为 NaN。
- 情绪五段：`emotion_series` 输出涨停家数、炸板家数、连板高度、炸板率、热度分位（涨停家数 0.7 + 连板高度 0.3，250 日滚动分位）与离散状态。增加两条状态约束：①前 5 日涨停 ≥8 后骤降至 ≤2 记为退潮；②零涨停且近期未活跃记为冰点，避免把清淡期误标为退潮。
- 真实数据（2026-10-30，336 只有日线标的）：`break_rate=0.3974`（涨停池 zt=47、zb=31）、`emotion_cycle=3`（高潮）、`limit_up_state` 2 只、`limit_down_reversal` 7 只、`rps_120`/`rps_breakout`/`limit_shakeout` 各 336 列。`seal_quality` 因上游 `seal_rate`/`seal_amount` 全为 NULL 降级为 NaN，`data.extra["seal_quality_degraded"]=True`，未猜测填充。
- 情绪人工抽验：取热度前 5、后 5、连板高度 ≥5、零涨停且近期无活跃、高位骤降五类共 21 个交易日，人工判读与因子输出 21/21 对齐（100%，≥90%）。明细见 `data/reports/ticket35/emotion_audit.json`。
- IC 诊断：`rps_120` 155 个有效日 RankIC 均值 -0.0005、IR -0.002；`momentum_20` 255 个有效日均值 -0.0080、IR -0.034；两者末日截面相关性 0.586（同族不同窗口）。明细见 `data/reports/ticket35/rps_ic.json`。
- 三配置：涨停洗盘、趋势跌停反包、RPS 动量突破已写入 `strategy_config`（id 11–13）。2026-10-30 真实信号分别为 0 / 0 / 7 只（RPS 动量突破前 7 名全部通过 `rps_breakout=1` 与 `rps_120≥0.90` 双重约束）。
- 回测：三配置均通过 `run_strategy_backtest` 跑通（2026-10-24~10-30），报告强制包含 `fill_feasibility: "unverified"` 与说明文案，落盘 `data/reports/ticket35/*.json`。
- 测试：`tests/test_ticket35.py` 16 项通过；联合回归 `test_ticket13/18/21/34/35` 共 108 项通过；ruff 通过。已有配置的 `test_ticket21` 因子面板同步补充 4 个新因子。
- 数据限制：涨停池接口仅暴露最近交易日，历史情绪状态依赖 336 只有日线标的按收盘价复现；全市场回溯完成后需按全量标的重算。

## 2026-11-02 复核：全市场重算后的真实数字

原「真实数据」段基于 **336 只有日线标的** 的残缺面板与一次失败的涨停池入库，
本节用全市场 5,226 只重算的结果替换。

**seal_quality 的根因不是「字段缺失」**。当时判定为
「上游 `seal_rate`/`seal_amount` 全为 NULL → 降级 NaN」，两个细节都错了：

- `seal_rate` 恒为 NULL 是**源能力限制**（东财涨停池/炸板池不提供封单率，
  `quant/data/limit_pool.py` 文件头已注明），不是数据缺失；
- `seal_amount` 实际有值：`limit_pool` 1,169 行中 zt 行 765 条、`seal_amount` 非空 719 条。
  当时为空是因为**涨停池入库本身没跑成功**，池子里没有可用记录，
  因子的 `seal_amount / circ_mv` 回退口径无从发挥。

修好入库后（`limit_pool` 现有 zt 765 / zb 404，覆盖 2026-10-12~10-30 共 15 个交易日），
`seal_quality` 正常产出：15 日 × 477 列面板落盘 **711 行非空**，
2026-10-30 单日 **47 只**有封板质量值，`seal_quality_degraded=False`。

同批全市场重算（`scripts.recompute_factors --start 2026-10-12 --end 2026-10-30`）：

| 因子 | 面板 | 落盘非空行 | 对比原票面 |
| --- | --- | --- | --- |
| `break_rate` | 15 日 × 5,226 | 78,390 | 原 336 列 |
| `emotion_cycle` | 15 日 × 5,226 | 78,390 | 原 336 列 |
| `rps_120` | 15 日 × 5,187 | 77,761 | 原 336 列 |
| `rps_breakout` | 15 日 × 5,019 | 73,909 | 原 336 列 |
| `limit_up_state` | 15 日 × 500 | 757 | 原「2 只」 |
| `seal_quality` | 15 日 × 477 | 711 | 原「全 NaN 降级」 |

**生命周期把两个形态因子判下了场，这是设计行为不是回归**（`factor_lifecycle_log` as_of 2026-10-30）：

- `limit_shakeout` → **retired**：连续 7 个月 RankIC=0.000201 / IR=0.00276 不达标；
- `limit_down_reversal` → **review + 降权**：连续 3 个月不达标（RankIC=0.258 / IR=0.354，IR 未过 0.5）。

因此本票出厂三配置里的「趋势跌停反包」与「涨停洗盘」所用因子已不在 active 集内：
`scripts/recompute_factors` 会拒绝非 active 因子（本次重算即因此改跑其余 6 个），
配置要恢复使用需先按票 37 的流程 unpin/复活并留人工判定依据。
票面「三配置可回测」在**回测链路**意义上仍成立（配置与历史信号可跑通），
但**当前生产状态**下这两个配置引用的是 review/retired 因子，不能出榜。
