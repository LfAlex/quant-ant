# 86: 退出委员会（ExitRules v2）

**What to build:** 持仓退出从"单选一模式"升级为"分层条件列表 + 优先级仲裁"：箱体破位、均线破位、ratchet 跟踪止盈、爆量滞涨背驰条件止盈、改进时间止损同场竞技，每次退出带原因留痕。设计原则：**综合仲裁，不写死单一条件**——固定百分比只做最后兜底，固定 R 止盈只留给均值回归风格。

**Blocked by:** 81

**Status:** done（2026-12-05）
**Triage:** ready-for-agent

## 背景

- 现行库里 25 个带退出规则的配置全部是保守档：11 个 `pct 5–8% + 2R 固定止盈 + 15–30 天`，`trailing_take_profit` **全部 = none**——吊灯跟踪与保本上移一个都没用上。"卖在刚启动"的机制性根源就是固定 2R 收益天花板。
- 用户直觉映射：跌破箱底（box_state 因子已有，缺退出模式）、跌破 20 日均线（ma_cross 均线计算已有）、爆量高位滞涨背驰止盈（chan_top_divergence 已实现，缺量能确认组合）。
- 市面证据（2026-12 拉取）：止损类型影响比想象小、与风格强耦合；吊灯利于趋势、伤害均值回归；背驰单独不可靠、需量能确认；15–20% trailing 在四项学术研究中表现最好。

## 改动点

1. **新止损模式**：`ma_break`（收盘连续 N 日破位，或破位 − β×ATR 防假摔；周期按风格 10/20/60）；`box_break`（收盘破箱底 − 0.5×ATR，箱体口径复用结构因子计算）。均收盘确认、次日开盘卖。
2. **ratchet 跟踪止盈**：`trailing_take_profit` 新增 `ratchet`——浮盈 ≥1R 止损上移至成本、≥2R 自动切 ATR 吊灯，只上移不下移；趋势/突破出厂预设删除 `take_profit_r`，R 止盈只留均值回归风格（超跌反弹、背离反转类）。
3. **climax_exit 条件止盈**：爆量（量比 ≥2.5 或成交量 20 日 z-score ≥3）**且**（滞涨：日涨 ≤1% 且上影线 > 实体 2 倍；或顶背驰）共振触发。单条件不触发。
4. **时间止损改进**：最长持有增加"未达 1R 才触发"开关；浮盈已达标转交跟踪止盈管理，不搞到期无条件卖。
5. **exit_stack + 分层仲裁**：配置从单模式扩展为条件列表（未配置 = 旧行为，向后兼容）；分层 L0 硬风控（单笔熔断，不可配置绕过）> L1 事件止盈 > L2 结构止损 > L3 跟踪止盈 > L4 时间止损；同日多触发按层取一，exit reason 与全部触发条件写入事件表（复用票 81 events 基建，新增 `exit_committee` 事件类型）。
6. **执行语义不变**：T+1、跌停/停牌顺延复用 rolled_over、ATR 预热不足回退兜底。

## 验收

- [x] 旧配置（未配 exit_stack）回测成交与净值逐笔不变（回归）
- [x] ma_break/box_break 单测：假突破不触发、收盘确认次日卖、数据不足回退
- [x] climax_exit 单测：三条件组合真值表（单条件不触发）
- [x] ratchet 晋级单测：1R→成本、2R→吊灯、只上移不下移
- [x] 同日多条件触发：按层仲裁只成交一次，留痕含全部触发条件
- [x] 时间止损：浮盈 ≥1R 时不触发、<1R 时触发
- [x] `ruff check` 通过

## 执行备注（2026-12-05）

- **配置扩展**（`quant/strategy/config.py`）：`stop_loss_mode` 新增 `ma_break`、`box_break`；
  `trailing_take_profit` 新增 `ratchet`；新增 `ma_break_window`(20)/`ma_break_confirm_days`(1)/
  `ma_break_atr_beta`(0.3)、`box_lookback`(20)/`box_break_atr_beta`(0.5)、
  `time_stop_requires_below_1r`(False)、`climax_exit`(False) 及量能/滞涨/背驰参数、
  `exit_stack`(None)。全部默认值保持旧行为；`exit_stack=None` 时走原顺序：
  时间止损 → donchian → 价格止损 → 止盈。
- **ma_break / box_break**：用前一交易日收盘确认，次日开盘卖；均线为 `ma_break_window`
  收盘均值，连续 `ma_break_confirm_days` 日低于 `MA − β×ATR14` 才触发；箱底为前
  `box_lookback` 日最低价，跌破 `箱底 − β×ATR14` 触发。盘中跌破不触发。数据不足时
  不生成结构信号，`stop_loss` 仍作为兜底价格止损（ATR 预热不足同样回退）。
- **ratchet**：浮盈 ≥1R 止损上移至成本，≥2R 切 `最高价 − trailing_atr_mult×ATR`
  吊灯；只上移不下移，收盘后更新、次日生效。R 取入场价 − 初始止损。
- **climax_exit**：前一日爆量（量比 ≥`climax_volume_ratio` 或成交量 20 日 z-score
  ≥`climax_volume_z`）且（滞涨：涨幅 ≤`climax_stall_gain` 且上影线 > 2×实体；或顶背驰）
  才触发，次日开盘卖；单条件不触发。顶背驰用「价格创 `climax_divergence_lookback` 日
  新高但 MACD 柱低于前高」的日线代理，未接入 chan 因子面板（回测底座无因子面板），
  与票 86 设计中的 `chan_top_divergence` 口径差异在此留痕。
- **时间止损**：`time_stop_requires_below_1r=True` 时，仅在浮盈未达 1R 时执行最长持有；
  已达 1R 交由跟踪止盈。无可用初始止损（算不出 R）时按未达 1R 处理。
- **exit_stack 分层仲裁**：配置后启用委员会模式，分层
  L1 事件止盈（`take_profit`/`climax_exit`）> L2 结构止损（`stop_loss`/`donchian_exit`/
  `ma_break`/`box_break`）> L3 跟踪止盈（`trailing_stop`）> L4 时间止损；L0 单笔硬风控
  不在本回测底座内（由外部风控执行）。同日多触发按层取第一条，卖单只发一次；多触发时
  写 `exit_committee` 事件，`detail={"triggers": [...]}` 保留全部触发条件，`reason`
  为胜出条件。跟踪止损仅在委员会模式下区分 `trailing_stop`；旧模式仍记 `stop_loss`。
- **执行语义**：T+1、涨跌停/停牌顺延 `rolled_over`、ATR 预热不足回退均未改变。
- **出厂预设**：趋势/突破类（Sequoia 6 个、缠论三买/笔上攻、S19/S20/S21/S24/S25/S27/
  S28/S30/S10/S15/S35、RPS 动量突破）删除固定 `take_profit_r`，改 `trailing_take_profit:
  ratchet`；均值回归/背离反转类（S26、S33、S34、缠论底背驰）保留固定 R 止盈。
- **存量配置同步（2026-12-05）**：用升级后的 `scripts/apply_factory_exit_rules.py`
  原位更新 active+draft 共 19 个 id（313/315、506–509、511–513、517–520、524–529），保留
  strategy_id 与版本号，仅替换 exit_rules 并刷新 lineage.config_hash；S26/S33/S34/S38/
  S37 语义未变未改写，retired 历史版本不动。dry-run/落库明细见
  `data/reports/ticket86/exit_rules_sync_dry_run.json` 与 `exit_rules_sync.json`；
  复跑 dry-run 为 0 变更。
- **前端**：`BacktestPage` 补充新退出原因中文标签与规则摘要（均线/箱体/结构/ATR、
  ratchet、exit_stack）；`StrategyPage` 退出规则表单补齐 7 种止损方式（含唐奇安/ATR/
  结构/均线/箱体）与 4 种止盈跟踪方式的入口，并按所选模式显示周期、确认天数、ATR
  倍数/缓冲等参数；未在表单暴露的 `exit_stack`/`climax_*` 仍从原配置原样保留。
- **测试**：`tests/test_ticket86.py` 16 项（配置校验、旧路径回归、ma/box 假突破与确认、
  climax 真值表、ratchet 1R/2R 与不下移、同日仲裁、时间止损 1R 分支、出厂预设口径）；
  `ruff check` 与前端 `BacktestPage.test.js` 通过。

## 追加：多条件止损/止盈与逐条件与/或（2026-12-05）

- **配置**：`ExitRules` 新增 `stop_loss_conditions` / `take_profit_conditions`，每项为
  `{ mode, join }`；`join` 表示与上一条条件的关系（首个条件归一为 `and`）。列表为空非法，
  条件类型不可重复；与 `exit_stack` 互斥；`fixed_r` 必须有 `take_profit_r`，`trailing`
  必须选 breakeven/atr/ratchet 之一，`climax_exit` 开关需与止盈条件一致。旧配置未设
  条件列表时仍按单 `stop_loss_mode` + `take_profit_r`/`trailing_take_profit`/`climax_exit`
  推导，行为不变。
- **语义**：`join=or` 开启新的一组，组内条件为与，组间为或（标准与优先）。因此全部
  `and` 等价“全部触发”，全部 `or` 等价“任一触发”，也支持混合如 `A 或 (B 与 C)`。
  止损、止盈两组各自求值，任一组成立即退出；时间止损独立，不参与与/或。
  同日多条件仍按 L1 止盈 > L2 止损 > L3 跟踪 > L4 时间仲裁一次，`exit_committee`
  事件含 `joins`、`triggers`、`keys`。
- **回测**：仅当条件列表存在时走多条件分支；价格止损按各模式独立价位判定，
  均线/箱体/唐奇安仍用前收确认次日开盘卖；同一止损价位集合取最紧作为 R 基准。
  T+1、涨跌停顺延、ATR 预热兜底不变。
- **前端**：`StrategyPage` 改为“+ 添加条件”行式编辑——每行一种止损/止盈类型并只展示
  该类型参数，行间选择“与/或”，删除行不影响其余条件；`fixed_r` 自动补 2R、
  `trailing` 自动补 ratchet，清空止盈会同时关闭 `take_profit_r`/`trailing_take_profit`/
  `climax_exit`，保存前用 `configFromForm` 再归一化。
- **测试**：`tests/test_exit_multi.py` 7 项（校验、任一/全部止损、或分组+组内与、
  全部止盈独立于止损、时间止损独立、防重入）；`tests/test_ticket86.py`、
  `tests/test_exit_rules.py` 回归通过；`StrategyPage.test.js` 18 项；`ruff check` 通过。

## 追加：可删行、行内说明与保存校验（2026-12-05）

- **新增条件**：`止损条件` / `止盈条件` 标题右侧改为「+」按钮，点击在该组下方
  追加一条空白条件行；行内选择类型后才显示该类型的参数与中文说明，不再使用底部
  「+ 添加…」下拉。
- **行内说明**：7 种止损与 3 种止盈各配一行中文说明（百分比、前侧阳线、唐奇安、
  ATR、结构、均线破位、箱体破位；固定 R、跟踪止盈、爆量滞涨），选中即展示。
- **任意删除**：去掉「最后一条止损不可删」限制，止损、止盈的每一行都可删除；
  删除行后该组可为空。
- **保存校验**：启用退出规则时，前端保存前要求止损、止盈各至少保留一条，空白行
  会提示「第 N 条…未选择方式」；禁用退出规则时不校验。后端在新建/保存接口
  （`_validate_config`）执行同样校验，避免绕过前端直接提交；读取、克隆与回测
  历史配置不做此限制，兼容存量 stop-only 配置。
- **配置语义**：条件列表为 `[]` 表示该组已清空，只有 `None` 才回落旧单条件口径；
  删除百分比止损行后不再保留隐式 `stop_loss`。`ExitRules` 允许空组，仅拦重复类型。
- **测试**：`tests/test_exit_multi.py` 新增空组可加载与保存校验共 9 项；
  `tests/test_ticket25.py` 新增空组 422 与完整配置 201；`StrategyPage.test.js` 21 项
  通过；`ruff check`、完整 vitest（373 项）与 vite build 通过；浏览器实测
  「+」新增、选型说明、删最后一行、保存拦截均符合预期。
