# ETF 排序与行业资金流单日图

## Context

市场分析页已有 ETF 近三日明细和行业三日热力图，但 ETF 表格不能按金额排序，行业资金流也缺少便于观察某一天各行业流入、流出排名的视图。本次只调整市场分析前端，复用 `/api/market/{date}` 已返回的数据，不新增接口或改变资金流计算口径。

## 实施方案

### 1. ETF 金额列排序

修改 `web/src/pages/MarketPage.jsx`：

- 抽出可测试的 ETF 表格列构造函数和可空数值比较函数。
- “近3日累计”默认降序；三个单日金额列和累计列均启用 Ant Design Table 的点击升序/降序。
- 每日列通过 `row.daily[index]?.estimated_amount` 比较，累计列通过 `cumulative_estimated_amount` 比较；`null`/`undefined` 保持缺失语义，不按 0 参与金额展示。
- 保留现有 ETF 行数据、分页和其他列，不增加受控排序状态。

### 2. 行业单日资金流图

修改 `web/src/pages/MarketPage.jsx`：

- 在现有“行业资金流（近3日）”卡片中保留三日热力图，新增“单日行业净流入排名”横向柱状图。
- 使用 `Segmented` 在 `industry_fund_flow.trade_dates` 的三个交易日之间切换，默认最新交易日；分析日变化后自动回退到当前数据的最新日期。
- 新增可测试的 `buildIndustryDailyFlowOption(flow, tradeDate)`，从每个行业 `daily[]` 中匹配所选日期，按金额降序展示全部行业；流入为红、流出为绿，缺失值不补 0，tooltip 展示金额和覆盖率。
- 复用 `EChart` 已注册的 `BarChart`，图表高度随行业数量调整，无需新增依赖或后端字段。

### 3. 测试

扩展 `web/src/pages/MarketPage.test.js`：

- 验证 ETF 累计列默认降序、四个金额列均配置双向排序，以及缺失值比较行为。
- 验证单日行业图按日期取数、金额排序、红绿颜色、覆盖率和缺失金额处理。

### 4. 资金流拉取任务说明

最终在答复中明确：

- 自动拉取由“日终主链路”完成，调度 job id 为 `daily_pipeline`，默认 Asia/Shanghai 周一至周五 15:40 触发并二次校验交易日。
- 调用链为 `DailyPipeline` → `DefaultBackend._refresh_alt` → `refresh_alt_data` 的 `fund_flow` 项 → `DefaultAltDataSource.fund_flow` → 东财优先、同花顺备用的全市场排行 → `store_fund_flow`；`alt_data` 默认开启。
- `scripts/ingest_fund_flow.py` 是手动当日采集/历史回补脚本，不是独立自动任务；市场分析页只读数据库。

## 验证

1. 运行 `npm --prefix web test -- --run web/src/pages/MarketPage.test.js`（按项目现有 Vitest 工作目录调整参数）。
2. 运行前端完整测试和生产构建。
3. 运行行业资金流相关后端回归测试，确认未改变 API 契约。
4. 浏览器检查 ETF 默认顺序及四列升降序、三个日期切换、图表金额/覆盖率提示和缺失数据展示。
