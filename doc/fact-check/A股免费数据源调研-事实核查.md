# A 股免费/开源数据源事实核查（面向个人 AI 辅助量化选股+回测）

> 核查日期：2026-10-11（本报告以"当前"指该时点）。所有结论均来自可核验的一手来源（官方文档、PyPI 元数据、GitHub 仓库、交易所/媒体原文），来源链接见各节末尾。
> 核查方法说明：本次 `web_search` 工具因 API key 失效无法使用，改用直接抓取官方文档、PyPI、GitHub 与交易所/权威媒体报道原文，并实测 baostock 官方服务器数据范围。

---

## 一、各数据源现状与可靠性（2024–2025 持续更新）

### 1. AkShare ⭐ 首选免费源
- **性质**：MIT 开源，免费、无需 token。最新版本 `1.19.1`（2026-09-30 发布），`requires_python >=3.11`（即 3.11/3.12 可用）。GitHub `akfamily/akshare` 22,886 stars，持续活跃（最后推送 2026-10-07）。
- **日线 OHLCV + 复权**：核心接口 `stock_zh_a_hist`（数据源：东方财富），参数 `adjust` 支持 `''`（不复权）/ `qfq`（前复权）/ `hfq`（后复权），`period` 支持 daily/weekly/monthly，覆盖沪深京 A 股，自上市日以来的全部历史，按日更新（收盘后取当日）。另有 `stock_zh_a_daily`（新浪源，官方已标注"多次获取容易封禁 IP，建议改用 stock_zh_a_hist"）。
- **财务/估值**：`stock_balance_sheet_by_report_em`、`stock_profit_sheet_by_report_em`、`stock_cash_flow_sheet_by_report_em`（东方财富三大报表）；`stock_financial_abstract`（新浪关键指标）；`stock_a_indicator_lg`（乐咕 A 股每日 pe/pb/股息率等估值指标）。同花顺个股资金流 `stock_fund_flow_individual`，东方财富个股资金流 `stock_individual_fund_flow`（主力/超大单/大单/中单/小单净流入，近 100 交易日）。
- **行业/概念映射**：东方财富行业板块/概念板块成分股、同花顺概念板块、同花顺行业、申万行业等接口齐全。
- **龙虎榜/涨跌停/两融**：`stock_lhb_detail_em`（东财龙虎榜详情，含净买额/买入/卖出）、`stock_zt_pool_em`（涨停股池，仅近期）、`stock_zt_pool_zbgc_em`（炸板股池）、`stock_margin_detail_sse`（上交所两融明细，从 2012 年起全历史）、`stock_margin_detail_szse` 等。两融标的/保证金 `stock_margin_ratio_pa`（平安证券源）。
- **北向资金**：⚠️ 官方文档明确标注 `stock_hsgt_fund_min_em`（北向分时）"**20240513 起数据源不再提供数据**"（对应交易所停披露）。`stock_hsgt_hist_em`（北向历史净买额，数据自 2014-11-17 起）与 `stock_hsgt_fund_flow_summary_em`（含"成交净买额"字段）依赖东财数据，**净买额类数据在 2024-08-19 后不再更新**（见第二部分）。`stock_hsgt_hold_stock_em`（沪深港通持股个股排行）仍可用。
- **限流/稳定性**：直接封装东财/新浪/同花顺等公开网页接口，接口会随上游改版而变动（需跟随 AkShare 升级），存在偶发封 IP 风险；无中心化限流。数据质量高、免费是主要优势，但无 SLA。
- 来源：https://akshare.akfamily.xyz/data/stock/stock.html ；https://pypi.org/pypi/akshare/ ；https://github.com/akfamily/akshare

### 2. Baostock ⭐ 日线+财务全免费的可靠补源
- **性质**：免费、无需 token（`login()` 匿名即可），自建官方服务器。PyPI `0.9.4`（2026-09-21），BSD 许可。官方 wiki 站当前为 JS 单页（正文需登录态），但 PyPI 描述与实测可确认能力。
- **实测数据范围**（2026-10-11 直连官方服务器验证）：
  - 个股 `sh.600000`（浦发银行）日线：首条 `1999-11-10`（上市日）→ 最新 `2026-10-09`，共 6520 条，**当日收盘后即更新**。
  - 上证指数 `sh.000001`：首条 `1990-12-19`。
- **日线 OHLCV + 复权**：`query_history_k_data_plus`，参数 `frequency=d/w/m/5/15/30/60`，`adjustflag=1`后复权 / `2`前复权 / `3`不复权（默认）。字段含 `open/high/low/close/preclose/volume/amount/turn/pctChg/peTTM/pbMRQ/psTTM/pcfNcfTTM/isST` 等，日线可同时带估值指标。另有 `query_adjust_factor`（复权因子）。
- **财务数据**：`query_profit_data`（盈利能力，含 roeAvg/npMargin/netProfit/epsTTM 等，实测 2024Q4 浦发有数据）、`query_operation_data`（营运）、`query_growth_data`（成长）、`query_balance_data`（偿债）、`query_cash_flow_data`（现金流）、`query_dupont_data`（杜邦）、`query_performance_express_report`（业绩快报）、`query_forecast_report`（业绩预告）、`query_dividend_data`（分红送股）。
- **行业/概念**：有 `query_stock_industry`（股票行业分类）。**概念板块映射无**（只到行业）。
- **缺口**：无龙虎榜、无涨跌停/连板/炸板、无两融、无北向资金、无主力资金流。数据覆盖个股上市以来但**指数最早 1990-12-19**。
- **Python 兼容**：纯 Python SDK（基于 socket），3.11/3.12 实测可用。
- 来源：https://pypi.org/pypi/baostock/ ；sdist 内 `history.py`/demo 源码；官方服务器实测。

### 3. efinance ⭐ 轻量东财源
- **性质**：MIT 开源、免费无 token。`0.5.9`（2026-07-17）。GitHub `Micro-sheep/efinance` 4,082 stars，活跃。
- **日线 OHLCV + 复权**：`ef.stock.get_quote_history()`，参数 `klt`（1/5/15/30/60 分钟、101 日、102 周、103 月）、`fqt`（0 不复权 / 1 前复权 / 2 后复权），`beg` 默认 `19000101`，数据源东方财富，自上市日起。README 示例显示贵州茅台从 2001-08-27 起。
- **财务**：`get_all_company_performance`（季度业绩：营收/净利润同比环比/ROE/毛利率/EPS/每股净资产等）。三大报表分季度接口需查 getter.py（东财源，基本齐全）。无完整 pe/pb 时序的独立估值接口（需自行算或配合 AkShare）。
- **特色/缺口**：有龙虎榜 `get_daily_billboard`（东财）。无涨跌停/连板/炸板接口、无两融、无北向。官方声明"仅供学习交流、不得商用"，遇到限流建议第三方替代。
- **Python 兼容**：`python 3.6+`，3.11/3.12 可用。
- 来源：https://github.com/Micro-sheep/efinance ；https://pypi.org/pypi/efinance/

### 4. adata
- **性质**：Apache-2.0 开源、免费无 token。`2.9.5`（2025-12-26）。GitHub `1nchaos/adata` 5,262 stars，活跃。定位"专注 A 股、多数据源融合切换"（东财/新浪/腾讯/百度/同花顺）。
- **日线 OHLCV + 复权**：`adata.stock.market.get_market(stock_code, k_type=1日/2周/3月, adjust_type=0不复权/1前复权/2后复权)`。⚠️ 源码注释明确"**目前只有前复权可用**，后复权/不复权标为占位"。东财源。
- **财务/估值/概念**：概念成分（同花顺+东财双源）、行业（申万）、个股所属板块/概念、股本、资金流（`get_capital_flow`）、龙虎榜（`sentiment.hot.list_a_list_daily`）、两融余额（`sentiment.securities_margin`）、北向资金（`sentiment.north.north_flow*`，但同样受交易所停披露影响，净买入类已失效）。
- **Python 兼容**：无版本限制声明，3.11/3.12 可用。
- 来源：https://github.com/1nchaos/adata ；https://adata.30006124.xyz/

### 5. QStock
- **性质**：MIT，免费开源，但**部分选股/回测功能仅供知识星球会员**（离线安装包）。`1.3.8`（2025-03-16），GitHub `tkfy920/qstock` 1,946 stars，**最后推送 2025-03-16，已超 1 年未更新**。
- **能力**：data 模块封装东财/同花顺/新浪（参考了 tushare/akshare/efinance），含行情、行业概念板块、资金流、基本面、宏观与新闻文本；另有 plot/选股/回测模块。
- **风险**：接口易受上游改版影响，且更新停滞，3.11/3.12 下的维护风险较高。
- 来源：https://pypi.org/pypi/qstock/ ；https://github.com/tkfy920/qstock

### 6. zvt（开源数据仓库）
- **性质**：GitHub `zvtvz/zvt` 4,311 stars，最后推送 2026-07-01（仍在维护但节奏慢）。定位为完整量化投研框架（数据落地到本地 MySQL/ClickHouse + 因子 + 选股 + 回测）。
- **特点/门槛**：需自建数据库落地数据，配置成本高，不适合"快速跑通日频"的起步阶段；数据抓取层同样依赖东财/新浪等公开源。
- 来源：https://github.com/zvtvz/zvt

---

## 二、北向资金（陆股通）净买入披露现状 ⭐ 关键政策变化

**结论：交易所确已取消北向资金"实时额度/实时成交额"与"日度净买入额"披露，分两阶段落地。**

1. **2024-04-12**：沪深港交易所（上交所/深交所/港交所）联合宣布将同步调整沪深港通交易信息披露机制。
2. **第一阶段 — 2024-05-13**：取消北向资金**盘中实时成交额/实时净买入**披露（此前的实时分时数据自该日起不再提供）。
3. **第二阶段 — 2024-08-19**：上交所/深交所分别公告，自该日起进一步调整沪深股通交易信息披露机制，**核心变化**：
   - 每个交易日**收市后**公布当日沪深股通**成交总额及总成交笔数、ETF 成交总额、前十大成交活跃证券名单及其成交总额**，并按月/年公布汇总（**不再公布"日度净买入额"**）。
   - **每季度**第五个交易日公布上季度末单只证券的沪深股通投资者**合计持有数量**（持股数据，非当日净买入）。
   - 港股通侧：盘中仅显示"额度充足/实时额度余额"，收市后公布买卖金额/笔数等。

**个人现在能拿到的替代资金流数据**：
- ✅ **两融余额**：融资融券交易汇总/明细仍由交易所每日披露（沪深两市/北交所，8:30 左右更新前一日），AkShare/Tushare/adata 均可取。
- ✅ **龙虎榜**：仍每日披露（含沪股通/深股通专用席位），AkShare/Tushare 可取。
- ✅ **主力资金/大单净流入**：东财/同花顺计算的个股资金流（主力/超大单/大单），非交易所官方口径，仍每日更新。
- ✅ **ETF 申赎**：ETF 份额规模（日频）数据仍公开。
- ❌ **北向当日净买入额**：官方已停；历史净买入额可回溯到 2024-08-16 为止（每经报道引用"截至 2024-08-16 北向累计净买入 A 股 1.76 万亿元"）。
- ⚠️ **保留的北向相关数据**：前十大成交活跃证券名单及其成交总额（收市后）、季度末持股数量——Tushare `hsgt_top10`（沪深股通十大成交股，18~20 点更新）即对应此项，仍有效。

- 来源：
  - 每日经济新闻《沪深港通交易信息披露机制8月19日调整》：http://www.nbd.com.cn/articles/2024-08-19/3511407.html （2024-08-19）
  - 人民网《沪深港通交易信息披露机制19日起调整》：http://finance.people.com.cn/n1/2024/0819/c1004-40301692.html （2024-08-19）
  - 新浪财经《北向资金重大变化：5月13日起不再披露实时成交额》（2024-05-12，搜狗检索摘要）
  - AkShare 官方文档对 `stock_hsgt_fund_min_em` 的标注"20240513 起数据源不再提供数据"：https://akshare.akfamily.xyz/data/stock/stock.html

---

## 三、Tushare 免费积分 vs 付费积分的实际边界 ⭐

**核心机制**（官方"积分与频次权限对应表"，doc 290）：
- 注册即得 **100 分**；修改真实资料 +20 分可到 **120 分（基础积分档）**。**120 分免费档：每分钟 50 次、每天 8000 次上限，可访问接口 = 仅"非复权日线数据"，其余接口无法调取**。
- **2000 分**：每分钟 200 次、每天 10 万次/API，可访问"各接口文档标注 2000 分要求的接口"（财务、龙虎榜、两融、估值等）。**获取方式：200 元/年购买（1:10 比例）或参与社区贡献**。
- **5000 分**：每分钟 500 次、常规数据无总量上限。
- **8000 分**：涨跌停/连板/THS 榜单等特色数据的门槛。
- 分钟数据、港美股、新闻、公告等为"**独立权限接口**"，与积分无关、单独付费（如历史分钟 2000 元/年）。

**各接口积分门槛（官方文档逐条核实）**：

| 数据 | 接口 | 积分门槛 | 备注 |
|---|---|---|---|
| 日线（未复权） | `daily` | **120 分即可** | 每天 15~16 点入库；单次 6000 条≈一只股票 23 年历史 |
| 日线前/后复权 | `pro_bar`(qfq/hfq) | 依赖复权因子（见下） | 复权用"分红再投"、按 end_date 动态复权 |
| 复权因子 | `adj_factor` | **2000 分**起 | 5000 分可高频 |
| 周/月线 | `weekly`/`monthly` | 基础档 | 随 daily |
| 利润表/资产负债表/现金流量表 | `income`/`balancesheet`/`cashflow` | **2000 分** | 仅单只股票；全市场需 vip(5000 分) |
| 财务指标(ROE 等) | `fina_indicator` | **2000 分** | 单只；全市场 `fina_indicator_vip` 5000 分 |
| 业绩预告/快报 | `forecast`/`express` | **2000 分** | 20~21 点更新 |
| 每日估值指标(pe/pb/ps/市值/换手) | `daily_basic` | **2000 分** | 15~17 点更新 |
| 龙虎榜每日明细 | `top_list` | **2000 分** | 2005 年至今 |
| 龙虎榜机构成交 | `top_inst` | **5000 分** | |
| 两融汇总/明细 | `margin`/`margin_detail` | **2000 分** | 8:30 更新前一日 |
| 个股资金流向(大单) | `moneyflow` | **2000 分** | 2010 年起 |
| 涨跌停/炸板/连板 | `limit_list_d` | **5000 分**（8000 更高频） | 2020 年起 |
| 连板天梯 | `limit_step` | **8000 分** | |
| THS 涨跌停榜单 | `limit_list_ths` | **8000 分** | 2023-11 起 |
| 概念/行业指数分类 | `ths_index` | **6000 分** | 概念/行业/特色指数 |
| 申万行业分类 | `index_classify` | **2000 分** | 2014/2021 两版 |
| 沪深股通十大成交股 | `hsgt_top10` | 未标注高门槛（18~20 点更新） | 对应 8/19 后保留披露项 |
| 北向净买入额 | （无专门接口/已随披露停更） | — | Tushare 现无"日度净买入额"接口 |

**结论**：Tushare 对"日频选股+回测"最有价值但**完全免费档（120 分）只能拿未复权日线**，复权因子/财务/估值/龙虎榜/两融全部要 **2000 分（≈200 元/年）**，涨跌停连板等情绪数据要 5000~8000 分。免费档无法满足"前/后复权 + 财务 + 估值"的组合。

- 来源：
  - 积分频次对应表：https://tushare.pro/document/1?doc_id=290
  - 积分获取办法：https://tushare.pro/document/1?doc_id=13
  - daily：https://tushare.pro/document/2?doc_id=27 ；adj_factor：doc_id=28 ；daily_basic：doc_id=32 ；income：doc_id=33 ；balancesheet：doc_id=36 ；forecast：doc_id=45 ；fina_indicator：doc_id=79 ；top_list：doc_id=106 ；top_inst：doc_id=107 ；margin：doc_id=58 ；margin_detail：doc_id=59 ；moneyflow：doc_id=170 ；limit_list_d：doc_id=298 ；limit_step：doc_id=356 ；limit_list_ths：doc_id=355 ；ths_index：doc_id=259 ；index_classify：doc_id=181 ；hsgt_top10：doc_id=48
  - 复权机制说明（分红再投/按 end_date 复权）：https://tushare.pro/document/1?doc_id=122

---

## 四、选型建议（针对"个人自用、AI 辅助编码、先免费开源跑通日频选股+回测"）

**推荐组合（全免费、无 token）**：
1. **主行情源：AkShare `stock_zh_a_hist`**（东财）—— 前/后复权、日/周/月线、上市以来全历史、按日更新，接口稳定度高。
2. **财务/估值补源：AkShare 三大报表 + `stock_a_indicator_lg`（pe/pb 时序）**；若需更规整的季度 ROE/成长/杜邦，用 **baostock**（自有服务器、全免费、无 token）。
3. **情绪/资金（可选增强）**：AkShare 龙虎榜 `stock_lhb_detail_em`、两融 `stock_margin_detail_sse/szse`、涨停股池/炸板股池、东财个股资金流。
4. **北向资金**：放弃"净买入额"因子（官方已停披露），改用 **两融余额 + 龙虎榜 + 主力资金流** 作为资金情绪替代；若要北向暴露度，用季度持股（`stock_hsgt_hold_stock_em`）或 Tushare `hsgt_top10`。

**不推荐**：免费档 Tushare（120 分只有未复权日线，无法满足需求）；QStock（停更风险）；zvt（配置过重，不适合起步）；efinance 仅作轻量补充（无两融/涨跌停）。

**环境兼容**：以上主源均兼容 Python 3.11/3.12；AkShare 已明确 `requires_python >=3.11`。
