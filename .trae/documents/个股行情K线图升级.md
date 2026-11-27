# 个股行情 K 线图升级计划

## Context

当前个股页已经用 ECharts 展示 K 线、MA、成交量、MACD、KDJ，后端也已有复权和部分指标计算，但图表组件仍内嵌页面、缺少 RSI/BOLL、后复权、日期区间、副图折叠和浏览器实时增量链路。目标是在不形成第二套指标口径、不伪造实时行情的前提下，升级为独立 KLineCharts React 组件，并接入可选 ClickHouse `indicator_daily` 缓存与 WebSocket 推送。

## 技术决策

- 图表采用 **KLineCharts**，利用原生多窗格和 `updateData` 增量更新；其他分时、筹码、资金流图继续复用 ECharts，不做无关替换。
- 指标只由后端计算。前端自定义 KLineCharts indicator 仅负责把后端数组映射为 figures，不执行 MACD/KDJ/RSI/BOLL 公式。
- 日/周/月继续使用现有原始日线和 `AdjustmentEngine`；实时分钟快照用于形成当前 K 线 bar 和分时点，不额外扩展历史分钟周期 API。
- ClickHouse 是指标缓存，不是另一套行情事实来源。未配置或不可用时应明确标记 Python 降级，历史图仍可使用。
- 当前 `build_realtime_source()` 没有生产供应商适配器。本轮实现完整 WebSocket 传输、注入接口和测试；无真实源时返回 `unavailable` 并保持历史模式，不用定时器或历史轮询伪造实时数据。

## 实施步骤

### 1. 统一后端指标与复权口径

- 新增 `quant/factor/indicators.py`，集中实现 SMA、MACD(12,26,9)、KDJ(9,3,3)、Wilder RSI(14)、BOLL(20,2)。
- `quant/stock_detail.py` 的 `_add_indicators()` 改为调用共享函数，保持现有 MA/MACD/KDJ 数值不变；新增 RSI 原始值（0–100）和 BOLL mid/upper/lower。
- `quant/factor/factors/rsi.py` 复用同一个 Wilder RSI 函数，再执行现有 `(RSI-50)/50` 因子标准化，增加图表值与因子值换算一致性测试。
- `build_kline()` 扩展 `adjust=qfq/hfq/raw`，直接复用 `calculate_qfq()` / `calculate_hfq()`；新增 `start/end` 过滤，先计算完整历史指标再截取区间，保证首根指标的 warmup 不随窗口改变。
- `StockDetailService.kline()` 在 qfq 和 hfq 下都加载公司行为事件，成交量和成交额不做复权。

### 2. 接入 ClickHouse `indicator_daily`

- 新增 `quant/data/indicator_store.py` 和 `QUANT_CLICKHOUSE_INDICATOR_TABLE` 配置，复用现有 ClickHouse 连接参数与可选依赖。
- 使用 `ReplacingMergeTree` 表，键包含 `symbol/trade_date/adjust/algorithm_version/source_hash`，字段覆盖 MA/MACD/KDJ/RSI/BOLL 与 `computed_at`。
- `source_hash` 由原始日线和公司行为输入生成，避免行情修订或复权事件变化后误用旧缓存。
- `StockDetailService` 日线查询先校验缓存版本；未命中则用共享 Python 公式重算并尽力写回。周/月指标仍由同一公式即时计算，不新增额外表。
- 响应 `indicator_meta` 标明算法版本、缓存命中或 Python 降级；缓存读写失败不影响原始 K 线返回，也不改变指标数值。

### 3. 扩展 REST 与 WebSocket 契约

- 扩展 `GET /api/stocks/{symbol}/kline`：`adjust` 支持 `hfq`，新增可选 `start/end` 日期并校验区间，保留原 `period/limit` 默认值。
- 响应新增用户要求的对齐视图，同时保留旧 `bars` 兼容视图：

```json
{
  "kline": [{"time":"2026-11-14","open":10.2,"high":10.5,"low":10.1,"close":10.3,"volume":123456}],
  "indicators": {
    "macd": {"dif":[],"dea":[],"hist":[]},
    "kdj": {"k":[],"d":[],"j":[]},
    "rsi": {"value":[]},
    "boll": {"mid":[],"upper":[],"lower":[]}
  }
}
```

- 所有指标数组与 `kline` 按索引对齐，warmup 缺失值使用 `null`；WebSocket 单根 bar 使用同一字段口径。
- 新增 `quant/intraday/stream.py`：单上游 `RealtimeSource` 消费、按订阅扇出、有界队列、序列号和断线清理；在 FastAPI lifespan 启停。
- `create_app()` 增加可注入实时源，新增 `/ws/stocks/{symbol}/bars?view=kline|intraday&period=&adjust=`。消息包含 `ready/bar/status/reset`、`seq`、`bar_status` 和实际来源。
- 新分钟追加、同分钟修正 upsert；序列缺口或上下文变化发送 `reset`，前端重新走 REST。 forming bar 合并历史数据后仍由后端重算指标。
- 无真实源时明确发送 `unavailable`；`web/vite.config.js` 增加 `/ws` 的 WebSocket 代理。

### 4. 抽离 React 图表组件并接入页面

- 在 `web/package.json` 增加 `klinecharts`。
- 新增 `web/src/components/StockKLineChart.jsx`，核心 props 为 `symbol/period/indicators`，可选 `adjust/start/end/realtime`；组件内完成初始化、ResizeObserver、窗格管理和销毁。
- 新增 `web/src/components/useStockKline.js`：负责 REST 首屏、参数切换竞态隔离、WebSocket 生命周期、重连和单根 bar append/upsert；增量使用 `updateData`，不重建图表、不全量请求。
- 主图显示 K 线 + MA，BOLL 为可切换主图 overlay；VOL/MACD/KDJ 副图可独立折叠，RSI 作为可选副图。折叠后重排窗格并保持横轴、缩放联动。
- `StockDetailPage.jsx` 删除内嵌 ECharts KLineChart，接入新组件；增加后复权、日期范围、指标开关和实时状态。页面保留其他现有图表与旧交互。

## 关键测试与验收

- 扩展 `tests/test_stock_detail.py`：旧 MA/MACD/KDJ 回归、RSI/BOLL golden values、qfq/hfq/raw、日期区间 warmup、空数据和非法区间、响应数组对齐。
- 新增指标、缓存和流测试：共享 RSI 与因子 parity；缓存命中/失效/写失败/连接失败数值一致；WebSocket 新 bar、同分钟修正、重复/乱序、缺口 reset、多客户端扇出、无源降级。
- 前端为增量 reducer 和窗格配置添加轻量测试，执行 `npm test` 与 `npm run build`。
- 执行 `PYTHONPATH=. .venv/bin/pytest -q`、相关 Pyright、`ruff check quant tests` 和 `git diff --check`。
- 浏览器验收：日/周/月、三种复权、日期区间、MA/BOLL、VOL/MACD/KDJ/RSI 折叠、缩放联动；无实时源时历史图可用且明确显示不可用，无控制台错误。
- 若本机 ClickHouse 已配置，执行真实建表和缓存命中/降级冒烟；否则如实标记真实 ClickHouse 验收受环境限制。生产实时行情验收同样以待接入供应商适配器为前置条件，不以测试回放替代。
