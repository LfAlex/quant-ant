# 38: 复盘模板 + 市场分析页

**What to build:** 后端四个复盘模板 API：涨停复盘（家数曲线/连板高度/炸板榜/封板质量）、龙虎榜复盘（席位/机构游资/净买额榜）、爆量复盘（量比×涨幅/换手异常）、情绪复盘（五段位置/两融/涨跌家数/温度计）；市场分析聚合 API（指数、行业热力、涨跌家数、涨停统计）。前端新增 `/market` 页面与 `/replay` 模板切换。

**Blocked by:** 35

**Status:** done

- [x] 四模板在真实数据日返回完整结构
- [x] 市场页含 ECharts 行业热力/涨跌家数/温度计
- [x] 页面无数据时显示明确空态而非报错
- [x] 复盘模板数据全部来自本地表，无新数据源
- [x] Playwright 冒烟：四模板切换无控制台错误

## 实现清单

| 模块 | 文件 | 说明 |
| --- | --- | --- |
| 聚合层 | `quant/market_review.py` | `limit_up_review` / `top_traders_review` / `volume_review` / `sentiment_review` / `market_overview`，全部读本地表与 `data/daily`、`data/snapshots` |
| 数据修复 | `quant/data/top_traders.py` | 龙虎榜明细改为 `龙虎榜买入额/卖出额/净买额` 字段，并用 `stock_lhb_stock_detail_em` 抓买卖前五席位按名称合并；`result=None` 视为无明细而非重试 |
| API | `quant/api/app.py`、`schemas.py`、`repository.py` | 5 个 GET：`/api/replay/{date}/{limit-up,top-traders,volume,sentiment}`、`/api/market/{date}` |
| 前端 | `web/src/pages/MarketPage.jsx` | 指数折线、涨跌家数环图、行业热力条形图、情绪温度计仪表盘、行业明细表 |
| 前端 | `web/src/pages/ReplayPage.jsx` | 四模板 Tabs：涨停（统计/曲线/梯队/龙头/炸板榜）、龙虎榜（席位榜/个股榜/明细）、爆量（爆量榜/换手异常）、情绪（温度计/五段因子/两融/曲线） |
| 导航 | `web/src/App.jsx` | 新增 `/market` 菜单与路由 |
| 测试 | `tests/test_ticket38.py` | 15 条：四模板聚合逻辑、空态、席位分类、温度计分段、临时 Parquet 爆量、API 路由与 OpenAPI |

## 真实数据证据（2026-10-30）

| 端点 | 结果 |
| --- | --- |
| `/api/replay/2026-10-30/limit-up` | 涨停 47 / 炸板 31 / 炸板率 39.7% / 最高 5 板；梯队 5 板 1 家、3 板 2 家、2 板 6 家、1 板 38 家 |
| `/api/replay/2026-10-30/top-traders` | 588 条席位记录、226 个独立席位、73 只个股；机构净买 7.49 亿、北向 16.34 亿、游资 30.77 亿 |
| `/api/replay/2026-10-30/volume` | 样本 336 只，量比 ≥2 共 20 只；榜首 000568.SZ（量比 2.82、涨幅 +10.01%） |
| `/api/replay/2026-10-30/sentiment` | 温度计 63.9，阶段「发酵」，趋势「降温」；涨 119 / 跌 207；两融余额 1.16 万亿、5 日 -294 亿 |
| `/api/market/2026-10-30` | 沪深300 -1.39% 收 3985.50；28 个申万行业热力；涨停 47/31、最高 5 板 |

龙虎榜重采：`ingest_top_traders --range 2026-10-19 2026-10-30` 后 `top_traders` 从 638 条（无席位、金额空）变为 5458 条（含买卖前五席位与金额）。

## 性能

- `load_recent_daily` 增加 300s 进程内缓存（日线每日更新一次），并让 `market_overview` 复用同一份当日截面。
- `/api/market/{date}` 冷启动 11.5s → 1.1s（缓存命中后 0.07s）；爆量与情绪模板各约 3.9s（首次扫描 360 个日线分区）。

## 浏览器冒烟

Playwright（chromium headless，1440×900）访问 `127.0.0.1:8011`：

- `/replay` 依次切换涨停/龙虎榜/爆量/情绪 4 个 Tab，控制台与 pageerror 均为 0；
- `/market` 渲染指数、环图、行业热力、温度计，无控制台错误；
- 选择非交易日 2026-10-25 后涨停模板显示「当日无涨停池数据」提示而非报错。
- 截图：`/tmp/pw-smoke/replay-*.png`、`market.png`、`replay-empty.png`。

## 已知数据限制

- `limit_pool` 历史入库未保留 `open_count/seal_rate` 细节（当前全为 0/NULL），故「一字板」与「平均封成比」偏保守；需补采或日终链路回填后恢复。
- 龙虎榜「中小投资者 / 自然人 / 其他自然人」为东财聚合口径（非营业部席位），当前归入游资类并参与个股汇总，展示时需知悉。
- 指数仅沪深300快照，行业热力依赖 `sw_industry_map` 最新映射，停牌/退市个股自然缺失。
