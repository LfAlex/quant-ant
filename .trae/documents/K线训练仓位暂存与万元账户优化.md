# K 线训练仓位、暂存与万元账户优化

## Context

当前训练以 100 万元为初始资金，持仓后不能再次买入，且提前结束只有强制卖出结算一种选择。需要改为更贴近仓位训练的 1 万元账户：训练中可多次加仓、减仓，只累计训练收益；生涯金额仅在最终结算时变化。未完成训练可以暂存并继续，且同一时间只允许存在一局未完成训练。同时补充当前仓位、边界文字和历史 K 线至今涨跌幅的可读性。

## 实施方案

### 1. 万元账户与可重复仓位交易

- 修改 [kline_training.py](../../quant/kline_training.py)：将新训练默认初始资金改为 10000，账户收益、买入持有基准和回撤统一读取会话配置中的 `initial_cash`。
- 移除“已有持仓不能买入”的限制。买入继续按剩余现金的全仓、1/2、1/3、1/4 计算可负担整手数量；现金不足 100 股时拒绝操作且不推进 K 线。
- 多次买入聚合当前 `open_round_trip` 的持仓数量、总成本和费用，保留首次买入根并维护加权买价；卖出继续按当前持仓比例和 100 股整数倍执行，复用现有成本分摊逻辑。
- 账户响应新增 `position_pct = market_value / total_equity × 100`，同步更新 [schemas.py](../../quant/api/schemas.py)。
- 训练中及暂存时不写生涯账户；自然结束或提前卖出结算时，继续复用 [kline_career.py](../../quant/kline_career.py) 的 `settle_career`，按生涯局前余额 ×（1 + 训练实际收益率）结算且只结算一次。

### 2. 暂存、继续与唯一未完成训练

- 复用现有 `active` 会话作为“已暂存、可继续”状态，不新增数据库状态或迁移；现有 PG 持久化已经保存进度、现金、持仓、操作和权益曲线。
- 修改 [repository.py](../../quant/api/repository.py)：创建训练时在同一事务锁定本 owner 的生涯账户行，再检查是否存在 `active` 会话；存在则返回 409，账户行锁保证并发创建也只能成功一局。最终结束后允许新建。
- 修改 [KlineTrainingPage.jsx](../../web/src/pages/KlineTrainingPage.jsx)：存在未完成训练时禁用天数选择和新建按钮，显示继续入口；409 后刷新记录。
- “提前结束”改为三个选择：继续训练、暂存并退出、卖出结算。暂存只返回训练记录，不调用 finish、不结算；卖出结算沿用当前最后已揭示收盘价强制卖出流程。

### 3. 账户与图表展示

- 训练账户面板新增“当前仓位”百分比，更新所有“初始 100 万元”文案为“初始 1 万元”。
- 前端买入按钮仅因空仓资金不足、进行中或已结束而禁用，不再因已有持仓禁用；卖出仍以有持仓为前提。
- 修改 [KLineChartView.jsx](../../web/src/components/KLineChartView.jsx)：模拟开始/结束保留虚线和文字，文字背景显式透明，不使用色块。
- 扩展 `buildTrainingTooltip` 接收当前最新已揭示 K 线收盘价，在本根“涨跌幅”后增加“至今涨跌幅”：`（最新已揭示收盘价 / 悬停K线收盘价 - 1）× 100%`。日/周/月均只使用 `session.bars` 最后一根，不能读取未来数据。

### 4. 回归测试

- 更新 [test_kline_training.py](../../tests/test_kline_training.py)：万元账户、连续加仓、部分卖出后加仓、费用和成本守恒、不足一手失败、仓位比例及结算口径。
- 更新 [test_kline_training_api.py](../../tests/test_kline_training_api.py) 与 [test_kline_training_career_pg.py](../../tests/test_kline_training_career_pg.py)：active 新建 409、暂存不结算、恢复后账户一致、提前/自然结束只结算一次、结束后可新建及并发创建约束。
- 更新前端 [KlineTrainingPage.test.js](../../web/src/pages/KlineTrainingPage.test.js) 和 [KLineChartView.test.js](../../web/src/components/KLineChartView.test.js)：持仓可买、当前仓位、暂存交互、透明边界及历史至今涨跌幅。

## 清空历史与端到端验证

1. 运行 K 线训练相关后端测试、前端测试及生产构建。
2. 按用户要求在事务中仅清空 `kline_training_career_settlement`、`kline_training_action`、`kline_training_session`、`kline_training_career_account` 四张训练表，重置序列并重新插入 `local` 默认生涯账户；不影响其他业务表。
3. 重启前后端，确认生涯余额、统计和新训练初始资金均为 10000，训练记录为空。
4. 浏览器走通：新建 → 多次买入/部分卖出 → 查看当前仓位与历史至今涨跌幅 → 暂存退出 → 新建被阻止 → 恢复原训练 → 提前卖出结算 → 生涯按收益率更新且允许再次新建；同时检查日/周/月 tooltip、边界文字和控制台错误。
