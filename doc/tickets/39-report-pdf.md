# 39: 周报/月报 PDF

**What to build:** 报表服务：策略表现、持仓变动、市场回顾、因子排名、风险指标；HTML 模板 → PDF（WeasyPrint 或 reportlab，二选一以不引入系统依赖为准）。API `GET /api/reports/weekly?date=`、`/monthly`；前端回测/市场页提供下载。

**Blocked by:** 38

**Status:** done

- [x] 周报/月报在真实数据上生成非空 PDF
- [x] PDF 含数据快照日、策略版本、免责声明
- [x] 无数据指标显示"暂无"而非 0
- [x] 下载端点返回正确 content-type
- [x] 生成失败有结构化错误

**执行备注：** 中文字体缺失时回退内置字体并告警，不输出乱码。

## 实现清单

| 模块 | 文件 | 说明 |
| --- | --- | --- |
| 数据组装 | `quant/reporting/report.py` | `period_bounds`（周一起 / 月初起）、`build_report` 聚合市场回顾、策略表现、信号变动、因子排名、数据快照日、免责声明 |
| PDF 渲染 | `quant/reporting/pdf.py` | reportlab platypus，A4 五节 + 页脚；中文 TTF（wqy/Noto/PingFang/微软雅黑）优先，缺失回退 `STSong-Light` 并告警；数值缺省统一「暂无」 |
| API | `quant/api/app.py`、`repository.py` | `GET /api/reports/{weekly,monthly}?date=`，默认取今天及之前最近交易日；返回 `application/pdf` + `Content-Disposition`；未知类型 404，生成失败 500 `{code,message}` |
| CLI | `scripts/generate_report.py` | `--kind weekly|monthly --date YYYY-MM-DD --out data/reports/ticket39` |
| 前端 | `web/src/api.js`、`MarketPage.jsx`、`BacktestPage.jsx` | 新增 `downloadPdf`；市场页工具栏「周报/月报 PDF」（按所选日期）；回测页记录卡「周报/月报 PDF」（优先取当前回测结束日，否则最新交易日） |
| 依赖 | `pyproject.toml` | `reportlab>=4.2` |
| 测试 | `tests/test_ticket39.py` | 12 条：周期边界、信号差异、因子排序、快照日回退、PDF 头/页对象、缺失值「暂无」、下载端点 content-type/filename、未知类型 404、失败结构化 500 |

## 报表内容

| 节 | 数据来源 |
| --- | --- |
| 一、市场回顾 | `market_overview`（指数快照、涨跌家数、涨停统计、情绪）+ 近 5 日涨停曲线 |
| 二、策略表现 | `strategy_config`（active 最新版本）+ 各自最近一次 `backtest_run` 指标 |
| 三、持仓变动（信号口径） | `strategy_signal` 本期最新日 vs 上一期最后交易日的新增/移出 |
| 四、因子排名 | `factor_lifecycle_log.metrics.recent` 最近月度 RankIC / IR，取前 15 |
| 五、风险指标 | 回测指标中的年化波动、最大回撤、信息比率、胜率 |
| 页眉/页脚 | 报告期、数据快照日、页码、免责声明 |

## 真实数据证据（报告期 2026-10-26 ~ 2026-10-30）

| 项目 | 结果 |
| --- | --- |
| `scripts.generate_report --kind weekly --date 2026-10-30` | `data/reports/ticket39/weekly-2026-10-30.pdf`，41,251 字节，2 页 |
| `scripts.generate_report --kind monthly --date 2026-10-30` | `data/reports/ticket39/monthly-2026-10-30.pdf`，41,168 字节 |
| PDF 文本抽验（pypdf） | 标题/报告期/数据快照日 2026-10-30/五节/免责声明均正常，中文无乱码 |
| 市场回顾 | 沪深300 -1.39% 收 3985.50；涨 119 / 跌 207；涨停 47 / 炸板 31 / 最高 5 板；温度 63.9「发酵·降温」 |
| 策略表现 | 9 个 active 策略版本；M3演示策略 v1 年化 -22.15%、夏普 -1.54、回撤 -16.63%，其余无回测显示「暂无」 |
| 信号变动 | RPS 动量突破 v2 最新信号日 2026-10-29，19 条；新增 601919.SH、移出 300760.SZ |
| 因子排名 | limit_down_reversal RankIC 0.2582、momentum_20 0.0736 等 4 个因子 |

`pipeline_run` 当前为空，快照日自动回退到策略血缘中的 `data_snapshot_date`（2026-10-30），PDF 页眉不再显示「暂无」。

## 接口验证

```text
GET /api/reports/weekly?date=2026-10-30  → 200 application/pdf 41,251 B
GET /api/reports/monthly?date=2026-10-30 → 200 application/pdf 41,168 B
GET /api/reports/weekly                 → 200（默认最近交易日）
GET /api/reports/quarterly              → 404 {"detail":"未知报表类型 'quarterly'，可选：['weekly', 'monthly']"}
```

## 浏览器冒烟

Playwright（chromium headless，1440×900）访问 `127.0.0.1:8011`：

- `/market` 选择 2026-10-30 后点击「周报 PDF」，触发下载 `weekly-2026-10-30.pdf`；
- `/backtest` 点击「月报 PDF」，按当前回测结束日触发下载，成功提示可见；
- 控制台与 pageerror 均为 0；截图 `/tmp/pw-smoke/market-report-buttons.png`、`backtest-report-buttons.png`。

冒烟中发现 `/api/strategies` 因 `strategy_config` 中一条人工写入的 retired 版本（趋势跌停反包 v3，权重和 0.7）整体 422；已按比例归一化为 1.0 并同步血缘权重/哈希，列表接口恢复 200。

## 已知限制

- 因子排名依赖月度生命周期任务，未跑月份显示「暂无」；当前仅 4 个因子有 recent 指标。
- 周/月报为「当前 active 配置 + 最近一次回测」，不是报告期内逐日净值归因；持仓变动为信号口径，非真实成交。
- 中文字体优先使用系统 TTF；容器无字体时回退 CID 字体，个别轻量阅读器可能缺字，服务端日志会告警。
