# K 线训练接入双盲筹码峰

## Context

个股详情已经支持在 KLineCharts 主图右侧绘制筹码峰，并随十字光标历史日期重算。K 线训练目前直接复用 `KLineChartView`，但缺少筹码数据和光标联动。训练具有双盲与防未来行情约束，不能直接调用 `/api/stocks/{symbol}/chip-distribution`，也不能把真实日期暴露给活跃训练。

目标是在训练的日、周、月及 5/10/15/30/60 分钟 K 线中显示同一套主图内嵌筹码峰；分时图暂不接入。筹码只使用当前会话已冻结、已揭示的不复权行情，保持与训练 K 线价格口径一致。

## 实施方案

### 1. 后端提供会话级筹码接口

新增：

`GET /api/kline-training/sessions/{session_id}/chip-distribution?period=day&cursor=123&window=120`

- `cursor` 为当前周期 K 线已有的脱敏游标，`window` 限制在 30～250；不接收 `symbol` 或 `end`。
- 在 `TrainingSession` 增加筹码计算方法：
  - 日/周/月复用 `_period_entries`，分钟复用 `_minute_period_entries`，按 `period_cursor` 或 `cursor` 定位所选 K 线。
  - 活跃训练仅使用 `revealed_only=True` 的数据；未知游标和超出已揭示范围的游标拒绝请求。
  - 从会话冻结的 `all_bars` / `_v5_visible_daily` 截取到所选交易日。v5 当前交易日仅揭示部分分钟时，使用已合成的部分日线 OHLCV，不回退读取完整日线。
  - 复用 `estimate_chip_distribution`，传入冻结的不复权行情且不使用公司行为复权，避免与训练原始价格轴不一致；算法和衰减口径与个股筹码保持一致。
- 响应显式白名单为 `cursor/revision/points/latest_close/average_cost/profit_ratio_pct/window/adjust/estimated/method`，其中 `adjust=raw`；剔除 `symbol/as_of/date`，错误信息也不得泄露股票身份或真实日期。
- 在 Repository 协议及 `PgRepository` 增加会话筹码方法，复用 `_kline_training_session`；在 API schemas 增加响应模型，并在训练 bars 路由附近注册接口。领域游标错误转换为现有 400 仓储错误，未知会话沿用 404，参数格式错误沿用 422。

关键文件：
- `quant/kline_training.py`
- `quant/api/repository.py`
- `quant/api/app.py`
- `quant/api/schemas.py`

### 2. 训练页接入现有主图筹码能力

在 `KlineTrainingSessionPage` 增加筹码状态与请求管理：

- 初始会话加载后，默认以 `session.bars` 最后一根已揭示 K 线的 `cursor` 请求筹码。
- 给 `KLineChartView` 传入现有 `chipDistribution`、`chipLoading` 和 `onCrosshairChange`；从 `crosshair.kLineData.cursor` 读取历史游标，无需真实日期。
- 复用个股页的 120ms 防抖、缓存和请求序号竞态保护；缓存键包含会话、周期、revision 和 cursor。
- 买卖/观望推进导致 revision 变化时刷新最新筹码并淘汰旧请求；切换会话或周期时清空缓存和旧筹码；加载更早历史不主动改筹码，只有十字光标停留时才按对应 cursor 重算。
- 分钟 K 线使用同一接口；独立 ECharts 分时视图不发起筹码请求。
- 保留现有 Overlay，不恢复独立筹码侧栏，不修改个股详情现有行为。

关键文件：
- `web/src/pages/KlineTrainingPage.jsx`
- `web/src/pages/KlineTrainingPage.test.js`

## 验证

1. 后端测试覆盖日/周/月及分钟 cursor 映射、默认最新与历史回看、动作推进后的 revision、未来游标拒绝、v5 半日仅使用已揭示 OHLCV，以及响应不含身份和真实日期。
2. 前端测试覆盖筹码请求参数、默认末根、历史 cursor、缓存/防抖/竞态、动作与周期切换失效，以及分时不请求。
3. 运行聚焦 pytest、训练页与 KLineChartView 前端测试、生产构建和 `git diff --check`。
4. 浏览器打开一局训练，确认筹码在 K 线主图右侧朝右显示，划过历史 K 线会变化，推进训练和切换周期后无未来数据或真实身份泄露，控制台无错误。
