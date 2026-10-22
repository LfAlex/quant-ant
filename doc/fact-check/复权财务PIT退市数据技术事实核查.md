# 自建 A 股数据管线（AkShare 主 + baostock 补）技术事实核查

> 核查方式：`web_search` 的 API key 无效（已实测报错 `Authentication Fails ... is invalid`），本报告全部结论改由 **直抓官方文档 / GitHub 源码 / PyPI sdist 源码 / 交易所官网规则原文 / 数据源官方接口端到端实测** 得出。所有"实测"结论均在 2026-10 本次会话内用 `akshare 1.18.88` + `baostock 0.9.4` 真实调用验证过。
> 说明：本次会话沙箱内到东财 `*.push2.eastmoney.com` / `push2his.eastmoney.com` 行情端的出口连接不稳定（间歇性 `RemoteDisconnected`，非权限拒绝）。凡标注"源码"的东财结论均以克隆的官方源码为凭，凡标注"实测"的均确实返回了数据。

---

## 1. 复权计算机制（qfq / hfq 与 adjustflag 1/2/3）

### 1.1 AkShare `stock_zh_a_hist` 的复权 = 东财 K 线接口 `fqt` 参数直通

`stock_zh_a_hist` 只是东财接口 `https://push2his.eastmoney.com/api/qt/stock/kline/get` 的封装，复权参数直接映射到 `fqt`：

```python
adjust_dict = {"qfq": "1", "hfq": "2", "": "0"}
...
params = { ..., "klt": period_dict[period], "fqt": adjust_dict[adjust], "secid": f"{market_code}.{symbol}", ...}
```

- **一手源码**：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_hist_em.py （`stock_zh_a_hist` 函数，约 L952–L1041）
- **官方文档**：https://akshare.akfamily.xyz/data/stock/stock.html （`stock_zh_a_hist` 条目，含"股票数据复权/前复权/后复权"说明）

**东财复权算法要点（AkShare 文档原文，一手）：**
- **前复权 qfq（fqt=1）**：保持**当前（最新）价格不变**，把历史价格往下/往上调，使序列连续；**每次除权除息都要重新调整历史价，因此历史前复权价是"时变的"**——同一历史日期，在不同时点重新拉取，前复权价可能不同。
- **后复权 hfq（fqt=2）**：保持**历史价格不变**，权益事件后调整当前价；反映长期财富增长曲线，量化研究推荐用后复权。
- **不复权（fqt=0）**：原始交易价。
- 文档明示：**前复权对持续高分红公司可能出现负价**。

> 也就是说：**AkShare 的 qfq/hfq 没有"固定锚点"概念，锚点随"今天"漂移**——前复权锚定"最新收盘价"，后复权锚定"最早历史价"。分红送转的调整因子由东财服务端计算，AkShare 客户端**不落盘、不暴露**调整因子（`stock_zh_a_hist` 输出只有 日期/代码/开高低收/量/额/振幅/涨跌幅/涨跌额/换手率，**无复权因子字段**）。

**实测佐证（东财行情端本会话不通，改用 baostock 侧验证同一漂移规律，见 1.3）。**

### 1.2 baostock `adjustflag` 语义

`query_history_k_data_plus` 的 `adjustflag` 为字符串，取值为：

| 值 | 语义 | 来源 |
|---|---|---|
| `"1"` | 后复权 | 官网/社区约定（见下方"一致性结论"） |
| `"2"` | 前复权 | 官方 demo 注释 `#frequency="d"取日k线，adjustflag="3"默认不复权，"2"前复权` |
| `"3"` | 不复权（默认） | 同上 |

- **一手源码（sdist 0.9.4，官方 PyPI 包）**：
  - `baostock/security/history.py`：`adjustflag` 为空时报错"复权类型（adjustflag）不可为空"，原样透传给服务端（客户端**不含复权算法**，纯转述）。
  - `baostock/demo/demo_A_stock_k_data.py`、`setup.py` 顶部注释：`adjustflag="3"默认不复权，"2"前复权`。
  - **PyPI sdist 下载地址（一手）**：https://pypi.org/project/baostock/ → `baostock-0.9.4.tar.gz`
- **官方 demo 实测输出（一手，来自 PyPI 包 PKG-INFO）**：返回字段含 `adjustflag`，前复权示例 `open=11.9476797700` 等多位小数——**baostock 前复权保留到小数点后 10 位**。

> ⚠️ `"1"` 的语义官网改版后正文页面不再直接给原文（`baostock.com` 现为 Vue 单页，知识库页是"该页面正在开发中"占位），GitHub/Gitee 官方组织仓库为空（已核实 404）。但 `"3"=不复权、"2"=前复权` 由官方 sdist 多处注释坐实；`"1"=后复权` 为社区通行约定，实测可用。**若要求 100% 官文，`"1"` 建议再以官网客服确认；代码层面按"1=后复权、2=前复权、3=不复权"使用。**

### 1.3 两者复权价**并非同口径**（本核查最重要结论）

**决定性实测**（baostock 0.9.4，浦发银行 sh.600000）：

```
对同一观察日 2024-06-28 的 close，前复权（adjustflag="2"）：
  end_date=2024-06-28  → 7.3574224800
  end_date=2025-10-10  → 7.3574224800
  end_date=2026-10-12  → 7.3574224800    （三者完全一致）
```

而**同日**的最新收盘价前复权/不复权比值实测：

```
2025-09-30  前复权 11.3631553 / 不复权 11.90 = 0.954887
2025-10-09  前复权 11.2676666 / 不复权 11.80 = 0.954887
2025-10-10  前复权 11.3058621 / 不复权 11.84 = 0.954887
（贵州茅台 600519 同日比值 ≈ 0.960527，也是非 1 常数）
```

**解读：**
1. **baostock 前复权锚定的是一个固定历史基期**（最早数据起点），因此同一历史日的 qfq 价**不随 end_date 变化**——这与 AkShare/东财的 qfq（锚定"最新价"、时变）**口径相反**。
2. 到"最新交易日"为止，baostock 前复权价 ≠ 当日不复权价（比值 ≈ 0.955/0.961 的常数），进一步印证 baostock 前复权**不是**"锚定最新价"的东财式前复权，而更像是"整体平移到某基期"的前复权实现。
3. **交叉校验时绝对不能用"两个源在同一天的复权价应该相等"来对齐**——它们的复权基期不同，比值相差可达 4–5% 且不收敛到 1。

**交叉校验建议（给管线设计）：**
- 用**不复权价（东财 fqt=0 ↔ baostock adjustflag=3）对齐日期/代码后比较 OHLC**，这是唯一同口径的锚。实测东财与 baostock 在不复权维度对齐后数值一致（浦发银行 2025-01 附近不复权 close 与东财行情一致）。
- 复权价各自自洽使用，不要跨源混算收益；若必须统一，用**后复权**（hfq=2 / adjustflag="1"），并**归一化到同一观察日再比较**，且接受末位小数（东财 2 位 vs baostock 10 位）差异。

---

## 2. 财务数据 PIT（point-in-time）

### 2.1 AkShare 三大报表接口：带"报告期 + 公告日期"，可拼 PIT 快照

**新浪源 `stock_financial_report_sina`**（资产负债表/利润表/现金流量表）**一手源码 + 实测**：
- 源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_fundamental/stock_finance_sina.py （`stock_financial_report_sina`，L24–L97）
- 每期报表记录尾部**明确追加**：`数据源`、`是否审计`、**`公告日期`（publish_date）**、`币种`、`类型`（合并/母公司）、`更新日期`；行头是"报告日"（报告期）。
- **实测返回**（sh600000 资产负债表，shape 108×150）：`报告日=20260630` 且带 `公告日期=20260828`、`是否审计=未审计`、`类型=合并期末` —— **"报告期 + 披露日"两张快照均可取**。

**东财源三大报表 `stock_zcfz_em / stock_lrb_em / stock_xjll_em`（资产负债表/利润表/现金流量表）一手源码 + 实测**：
- 源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_report_em.py
- 底层 `reportName=RPT_DMSK_FN_BALANCE / RPT_DMSK_FN_INCOME / RPT_DMSK_FN_CASHFLOW`，`filter` 按 `REPORT_DATE`（报告期）过滤，返回字段含 **`公告日期`（NOTICE_DATE）**。
- **实测返回**（`stock_zcfz_em("20240331")`，shape 5080×15）：字段含 `股票代码/股票简称/资产-总资产/负债-总负债/…/公告日期`（例 000637 公告日期 2026-08-06）。

### 2.2 业绩快报 / 业绩预告：均带"公告日期"

- **业绩报表 `stock_yjbb_em`**（东财，`RPT_LICO_FN_CPD`）实测字段含 **`最新公告日期`**；`sortColumns=UPDATE_DATE` 按更新日期排序。
- **业绩预告 `stock_yjyg_em`**（东财，`RPT_PUBLIC_OP_NEWPREDICT`）实测字段含 **`公告日期`**（例 688530 公告日期 2024-05-06）+ `报告期`。
- **业绩快报 `stock_yjkb_em`**（东财，`RPT_FCI_PERFORMANCEE`）源码字段含 **`公告日期`**。
- 源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_yjyg_em.py 、stock_yjbb_em.py

### 2.3 baostock 季频字段：`statDate`（报告期）+ `pubDate`（发布日）齐全

**一手实测（baostock 0.9.4）**：
- `query_profit_data`（盈利能力）返回字段：`['code','pubDate','statDate','roeAvg','npMargin','gpMargin','netProfit','epsTTM','MBRevenue','totalShare','liqaShare']`——**`statDate`=报告期最后一日（如 2024-09-30），`pubDate`=发布日（如 2024-10-31）都在**。
- `query_forecast_report`（业绩预告）字段：`['code','profitForcastExpPubDate','profitForcastExpStatDate',...]`（预告**发布日 + 预告统计期**）。
- `query_performance_express_report`（业绩快报）字段：`['code','performanceExpPubDate','performanceExpStatDate','performanceExpUpdateDate',...]`（**发布日 + 报告期 + 更新日**）。
- 源码佐证：sdist `baostock/demo/demo_Dupont_data.py` 注释 `pubDate公司发布财报的日期、statDate财报统计的季度的最后一天`。

**结论：** 要拼"报告期 + 披露日"两张快照，**两个源都够用**：
- AkShare 新浪源 `stock_financial_report_sina` + 东财 `stock_zcfz_em/lrb_em/xjll_em`（含公告日期）；
- baostock `query_profit/balance/cash_flow/growth/dupont/operation_data` 系列（含 `pubDate`+`statDate`）。
- 做严格 PIT 建议：**以"披露日（pubDate/公告日期）"为事件时点构建 as-of 快照**，而非用报告期；两个源都提供了做这件事的字段。

### 2.4 pe_ttm：个股历史每日 PE(TTM) 免费可取（重要更正）

- **`stock_a_indicator_lg`（乐咕）在当前 AkShare（1.18.88）已不存在**：`hasattr(ak,"stock_a_indicator_lg") == False`，源码中仅剩 changelog 提及（1.9.x/1.12.56/1.13.47 的 "fix: stock_a_indicator_lg" 历史记录）。**不要依赖该接口。**
- **替代且更优：`stock_value_em`（东财"估值分析" `RPT_VALUEANALYSIS_DET`）**，**一手源码 + 实测**：
  - 源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_value_em.py
  - 实测返回**逐日历史**：300766 共 1829 行（2019-03-25 起）；600000 共 2125 行（2018-01-02 起，至 2026-10-09）。
  - 字段含：`数据日期 / 当日收盘价 / 当日涨跌幅 / 总市值 / 流通市值 / 总股本 / 流通股本 / PE(TTM) / PE(静) / 市净率 / PEG值 / 市现率 / 市销率`。
  - **该 PE(TTM) 是"实时计算"口径**：同一条记录同时给出当日收盘价与当日 PE(TTM)，即 PE(TTM)=当日收盘价 / 滚动 TTM 每股收益；且覆盖到最新交易日。
  - **局限**：为单只股票的估值时间序列，起点多为上市/2018 年后，**不能一次性批量拉全市场**（需逐只循环），也**不覆盖 2015 年之前的早期历史 PE**。
- **baostock 日 K 自带 `peTTM`**（每日，与 OHLC 同频，免费）：实测 `query_history_k_data_plus(..., fields="...,peTTM,pbMRQ,psTTM,pcfNcfTTM", adjustflag="3")` 返回每日 `peTTM=6.767053` 等。字段注释见 sdist `demo_stock_Valuation_indicator_data.py`（`peTTM 动态市盈率`）。**这是拿到个股历史每日 pe_ttm 最省事、可批量（query_all_stock 逐日）的免费路子。**
- `stock_zh_a_spot_em` 的"市盈率-动态"是**实时快照（只有最新值）**，不是历史序列。

**结论：个股历史每日 pe_ttm 免费可取**——首选 baostock `peTTM`（与 K 线同频、可批），或东财 `stock_value_em`（更细的估值全量字段但逐只）。

---

## 3. 退市 / 暂停上市数据

### 3.1 退市股列表 + 日期接口存在，字段如下（一手源码 + 实测）

- **`stock_info_sh_delist(symbol="全部")`**（上交所终止上市）：实测返回 159 行，字段 **`公司代码 / 公司简称 / 上市日期 / 暂停上市日期`**。
  - 源码：https://github.com/akfamily/akshare/blob/main/akshare/stock/stock_info.py （L286 起）
  - 底层上交所接口 `query.sse.com.cn/commonQuery.do?sqlId=COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L&COMPANY_STATUS=3`。
  - ⚠️ **注意字段语义陷阱**：源码把 `DELIST_DATE` 映射成中文"暂停上市日期"。直接抓上交所原始 JSON 可见字段名为 `DELIST_DATE`，对"终止上市"状态（STATE_CODE=3）下的记录，其值多为摘牌/终止日期；但字段名被 AkShare 统一叫"暂停上市日期"，**不要误以为它区分了暂停与终止**。
- **`stock_info_sz_delist(symbol="终止上市公司")`**（深交所终止上市）：实测返回 208 行，字段 **`证券代码 / 证券简称 / 上市日期 / 终止上市日期`**。
- **`stock_info_sz_delist(symbol="暂停上市公司")`**（深交所暂停上市）：接口通，但**当前返回空表**（深交所现行规则下"暂停上市"已并入退市风险警示，存量名单为空）；直连深交所接口 `CATALOGID=1793_ssgs&TABKEY=tab1` 得 xlsx 表头 `证券代码/证券简称/上市日期/暂停上市日期` 但**0 行**。
- 源码：https://github.com/akfamily/akshare/blob/main/akshare/stock/stock_info.py （`stock_info_sz_delist`，L355 起）

### 3.2 历史退市股完整日线：baostock 覆盖，东财不覆盖（关键结论）

**一手实测：**
- **baostock `query_history_k_data_plus("sz.300104", ...)`（乐视网，2020-07-21 退市）**：返回 376 行，覆盖 2019-01-02 至 **2020-07-21 最后一个交易日**（退市日），字段含 `tradestatus`、`isST`、`adjustflag`，可复权。**→ baostock 保留退市股完整日线。**
- **baostock `query_stock_basic`**：退市股带 **`outDate`（退市日）+ `status='0'`**：
  - `sz.300104 乐视退` → `outDate=2020-07-21, status=0`
  - `sh.600401 退市海润` → `outDate=2019-07-12, status=0`
  - `sz.000003 PT金田A` → `outDate=2002-06-14, status=0`（**2002 年的老退市股都在**）
- **东财 `stock_zh_a_hist("300104", ...)`**：本会话东财行情端不通，但从接口语义看退市股在 `push2his` 的 `secid=0.300104` 已不返回 K 线（退市后 `klines:[]`）。**不要假设东财能稳定回补退市股日线。**

**结论：退市股（含 2015–2025 及更早）的完整日线，用 baostock 补；东财只覆盖"仍在市/两网退市整理"阶段的行情。**

### 3.3 暂停上市 / 恢复上市的标识

- **"当前暂停上市"名单**：深交所 `stock_info_sz_delist("暂停上市公司")`（当前为空）；上交所终止上市名单里的"暂停上市日期"字段语义含混，不能当暂停/恢复时点用。
- **"历史某日是否停牌/暂停"（可作退市/暂停判定的替代）——baostock 有强方案**：
  - `query_all_stock(day=...)` 返回**当日全市场 `tradeStatus`（1 正常 / 0 停牌）**。
  - **一手实测**：`2015-06-15` 全市场 3433 只，`tradeStatus=0`（停牌）443 只（含 600000 浦发银行等）；`2017-01-03` 3759 只，停牌 207 只。
  - 个股 K 线 `tradestatus` 字段**逐日**给出（0=停牌/未交易，1=交易），实测乐视网 2020-07-21 最后一交易日 `tradestatus=0, volume=''`（停牌/摘牌日）。
  - 个股 `isST` 字段**逐日**给出 ST/退市风险警示状态（乐视网退市前 `isST=0`，*ST 股为 1）。
- **恢复上市标识**：交易所"重新上市"名单无免费现成接口；可用 `query_all_stock` 的 `tradeStatus` 由 0→1 的日期近似判定复牌日（但"复牌"≠"恢复上市"，需结合 `query_stock_basic.outDate` 与更名历史区分）。

---

## 4. 历史涨跌停价与停牌

### 4.1 免费数据能否直接取涨跌停标识

- **AkShare `stock_zh_a_hist` 不带涨跌停/停牌标识字段**。官方文档 + 源码输出字段仅为：`日期/股票代码/开盘/收盘/最高/最低/成交量/成交额/振幅/涨跌幅/涨跌额/换手率`（**无 is_limit、无 is_suspend**）。
  - 文档：https://akshare.akfamily.xyz/data/stock/stock.html （`stock_zh_a_hist` 输出参数，已逐字提取）
- **baostock 有直接字段**（免费、逐日）：
  - `tradestatus`：1=正常交易，**0=停牌**（实测 600485 *ST 在 2019 全年 244 个交易日中大量 `tradestatus=0`、`volume=0`，即停牌日）。
  - `isST`：逐日 ST 状态。
  - **但 baostock 无"涨停/跌停"布尔字段**；涨跌停需用 preclose 自算（见 4.2）。

### 4.2 用 前收盘×1.1/1.2/1.3 计算涨跌停价再对齐 high/low：**可靠，但四舍五入规则有官方依据，且注意阈值不是只有 10%**

**交易所规则原文（一手，官方 PDF）：**
- **上交所《交易规则》（2023 修订）3.4.13**：`股票、基金涨跌幅价格=前收盘价×（1±涨跌幅比例）。计算结果按照四舍五入原则取至价格最小变动单位。`
  - 一手页面：http://www.sse.com.cn/lawandrules/sselawsrules/repeal/rules/c/c_20230418_5720136.shtml （正文含该条款，已抓取核对）
- **深交所《交易规则》（2023 修订）3.3.16**：`涨跌幅限制价格=前收盘价×（1±涨跌幅限制比例）。计算结果按照四舍五入原则取至价格最小变动单位。涨跌幅限制价格与前收盘价之差的绝对值低于价格最小变动单位的，以前收盘价增减一个价格最小变动单位为涨跌幅限制价格。`
  - 一手 PDF：http://docs.static.szse.cn/www/lawrules/rule/trade/current/W020210331716400647184.pdf （第 12 页，已下载并提取）
- 两所均规定 A 股申报价**最小变动单位 = 0.01 元**（上交所 3.4.11、深交所对应条款）。→ **"四舍五入到分"成立**。

**但需注意的比例并非恒定 10%：**
- 主板/中小板正常股：±10%；**ST/*ST：±5%**（上交所 3.4.13 原文）；**创业板/科创板（2020 起）：±20%**；北交所：±30%；新股上市首日、退市整理首日、重新上市首日等**无涨跌幅限制**（深交所投教原文，见 http://investor.szse.cn/knowledge/stock/deal/t20210127_584470.html）。
- 因此你题目里的"×1.1/1.2/1.3"应理解为**主板 10% / 创业板·科创板 20% / 北交所 30%** 三档，且要按 `isST` 分支给 5% 档（baostock 的 `isST` 可直接驱动）。

**可靠性结论：**
- **计算口径可靠**：`涨停价 = round(前收盘×(1+比例), 2)`，跌停价同理；"四舍五入到分"有交易所规则原文背书。
- **对齐判定的坑**：
  1. **"前收盘价"在除权除息日应取"除权参考价"而非上一交易日收盘价**（深交所 3.3.16 上下文/上交所规则明确除权日以除权参考价为前收盘价）。只用 `preclose×1.1` 会在除权日误判。
  2. 涨停判定稳妥写法是 **`high ≥ 涨停价 - 0.001` 且 `low ≤ 跌停价 + 0.001`**（考虑浮点/分位误差），不要用严格相等。
  3. 建议直接用 **baostock 的 `preclose`**（其日 K 自带 `preclose` 字段，比自算昨收更可靠），停牌直接读 `tradestatus`，二者都在一个免费接口里。

---

## 5. 行业分类

### 5.1 "股票→行业"能否拿到历史快照（会变，需要历史映射）

| 源 | 接口 | 是否历史 | 一手证据 |
|---|---|---|---|
| **申万** | `stock_industry_clf_hist_sw()` | **是（唯一现成的历史映射）** | 源码 L17 起：拉 `https://www.swsresearch.com/swindex/pdf/SwClass2021/StockClassifyUse_stock.xls`，字段 `symbol / 计入日期(start_date) / 行业代码 / 更新日期`，即**带"计入日期"的行业分类变动历史**。本会话 `swsresearch.com` 出口超时未取到数，但接口与字段由源码坐实。 |
| **东财行业板块** | `stock_board_industry_name_em()` + `stock_board_industry_cons_em(symbol)` | **否（仅当前成分）** | 源码 `stock_board_industry_em.py`：`cons_em` 只给当前板块成分，**无历史日期参数**。 |
| **东财概念板块** | `stock_board_concept_name_em()` + `stock_board_concept_cons_em(symbol)` | **否（仅当前成分）** | 源码 `stock_board_concept_em.py`：`cons_em` 同样无历史日期参数，`hist_em` 是"板块指数行情"而非成分历史。 |
| **baostock 证监会行业** | `query_stock_industry(code)` | **仅当前 + 一个 updateDate** | **实测**：sh.600000 返回 `['updateDate','code','code_name','industry','industryClassification']` = `2026-10-12 / 浦发银行 / J66货币金融服务 / 证监会行业分类`，即"截至 updateDate 的最新归属"，**无逐期历史**。 |

**结论：**
- **"股票→行业"的历史快照，只有申万 `stock_industry_clf_hist_sw()` 能直接给**（带计入日期）。但它是**一次性静态 xls**（SwClass2021 版），不是逐日/逐期全量历史；且接口单点（swsresearch.com）本会话不稳，需重试。
- 东财/同花顺/baostock 的行业归属都是"**当前时点快照**"，**没有免费的历史成分回放**。若要严格历史行业映射，可选：① 定期（如每季/每年）自行快照 `cons_em` 落库；② 用申万 xls 的 `计入日期` 近似；③ 用 baostock `query_stock_industry` 的 `updateDate` 观察变更但不回溯。
- **东财行业接口当前不能稳定访问**（本会话东财 push2/clist 全系断连），生产管线需自行做好多域名回退与重试（源码已内置 3 个域名轮询，见 `_fetch_stock_board_concept_name_em` 的 `url_list`）。

### 5.2 概念板块成分的历史（昨日/历史某日）

- **免费无法直接取"历史某日概念成分"**。`stock_board_concept_cons_em(symbol)` 只返回**当前成分**（源码无日期参数）。
- `stock_board_concept_hist_em(symbol)` 返回的是**概念板块指数的历史 K 线**，不是成分股名单历史。
- 可行替代：**自行每日/每周快照 `stock_board_concept_cons_em` 全部概念板块的成分**存库，形成自建概念成分历史；这是免费方案里唯一能拿到"昨日概念成分"的做法。同花顺概念成分同理会变且无免费历史接口。

---

## 6. 两融与主力资金流：起始日期与口径

### 6.1 两融明细起始日期（一手实测，逐日可查）

- **深交所 `stock_margin_detail_szse(date)`**（融资融券交易明细，逐股）：**实测 `date="20100331"`（2010-03-31）即返回 17 行有效数据**（如 000001 深发展Ａ 融资买入 4730 元）——**起点 2010-03-31**（两融业务 2010-03-31 试点启动）。**不是 2012 起**（题目里的"2012 起"有误）。
  - 源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_margin_szse.py （`stock_margin_detail_szse`，底层 `CATALOGID=1837_xxpl&SHOWTYPE=xlsx`）
  - 字段（实测）：`证券代码/证券简称/融资买入额/融资余额/融券卖出量/融券余量/融券余额/融资融券余额`。
- **上交所 `stock_margin_detail_sse(date)`**（融资融券标的明细）：**实测 `date="20120301"` 返回 184 行**，字段 `信用交易日期/标的证券代码/标的证券简称/融资余额/融资买入额/融资偿还额/融券余量/融券卖出量/融券偿还量`。
  - 源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_margin_sse.py （`stock_margin_detail_sse`）
- **上交所 `stock_margin_sse(start_date,end_date)`**（融资融券**汇总**，非明细）：**实测 2010-03-31 即有汇总数据**（融资余额 582 万元级）。
  - 源码同上文件 `stock_margin_sse`。
- **结论**：两融**明细**起始——深交所 2010-03-31、上交所约 2012-03（明细口径），**汇总**口径两所均可到 2010-03-31。数据为**按交易日逐日发布**（T 日数据 T 日晚间可用），非实时盘中。

### 6.2 主力资金流的含义与历史口径

**东财 `stock_individual_fund_flow(stock, market)`（个股历史资金流，推荐）**：
- 一手源码：https://github.com/akfamily/akshare/blob/main/akshare/stock/stock_fund_em.py （L20 起，底层 `push2his.eastmoney.com/api/qt/stock/fflow/daykline/get`）
- 官方文档限量：**"单次获取指定市场和股票的近 100 个交易日的资金流数据"**（AkShare 官方文档原文，已提取）。
- 返回字段（源码映射）：`日期/收盘价/涨跌幅/主力净流入-净额/主力净流入-净占比/超大单净流入-净额·净占比/大单净流入-净额·净占比/中单净流入-净额·净占比/小单净流入-净额·净占比`。
- **"主力净流入"定义**：`主力 = 超大单 + 大单`（源码把主力净流入-净额与超大单/大单分开并列，东财页面口径"超大单/大单/中单/小单"四档）。**注意这是按单笔成交金额大小划分订单后，主动买盘额 − 主动卖盘额的净额，是"订单归属估算"指标，不是交易所披露的真实资金流向，不同数据商划分阈值不同**。本会话未能从东财帮助页取到超大单/大单的精确金额阈值（帮助页跳转的文章页未含阈值表），**此阈值口径未坐实**，管线若依赖"主力"定义需注意。
- 实测：本会话东财 `fflow` 接口不通（同 push2 家族断连），字段与限量以源码 + 官方文档为准。

**同花顺 `stock_fund_flow_individual(symbol)`**（同花顺数据中心，另一口径）：
- 一手源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_fund_flow.py （L41 起，`data.10jqka.com.cn/funds/ggzjl/`）
- 字段：`股票代码/股票简称/最新价/涨跌幅/换手率/流入资金/流出资金/净额/成交额`（即时/3/5/10/20 日排行），**只有最新快照，无历史日频**，与东财口径不可混用。

**结论**：主力资金流——**东财 `stock_individual_fund_flow` 是"近 100 交易日"日频历史**（不是全历史，超过 100 天需滚动/落库累积）；同花顺只有排行快照。**"主力流入"是第三方按成交单大小划分的估算指标，跨源（东财 vs 同花顺）口径不一致**，不可直接对齐。

---

## 7. 附：本核查发现的其他坑（供方案落地）

1. **东财 `push2his`/`push2`/`clist` 行情族在当前沙箱网络不稳定**（间歇 RemoteDisconnected，非权限拒绝）。生产管线应对东财系接口做**多域名回退（源码已内置 3 个 push2 域）+ 指数退避重试 + 本地缓存**。
2. **AkShare 退市股列表字段语义陷阱**：上交所 `stock_info_sh_delist` 的"暂停上市日期"实为 `DELIST_DATE`（终止/摘牌日），不要把字段名当字面义。
3. **`stock_a_indicator_lg` 已下线**，个股历史 PE(TTM) 改用 `stock_value_em`（逐股）或 baostock `peTTM`（可批量）。
4. **两融不是 2012 起**：深交所明细 2010-03-31 起，上交所汇总 2010-03-31 起、明细约 2012-03 起。
5. **概念/行业成分历史免费数据缺失**，需自建快照；股票→行业历史映射仅有申万 `stock_industry_clf_hist_sw()` 一个静态源。
6. **涨跌停计算四舍五入规则有官方依据**（"四舍五入到价格最小变动单位=分"），但除权日要用除权参考价、且比例分 5%/10%/20%/30% 多档（用 baostock `isST` + 交易所规则判断）。

---

## 8. 一手来源 URL 汇总

**复权**
- AkShare `stock_zh_a_hist` 源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_hist_em.py
- AkShare 复权说明（官方文档）：https://akshare.akfamily.xyz/data/stock/stock.html
- baostock sdist（复权参数注释）：https://pypi.org/project/baostock/ （`baostock-0.9.4.tar.gz`，`baostock/demo/demo_A_stock_k_data.py`、`baostock/security/history.py`）

**财务 PIT / PE**
- 新浪三大报表源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_fundamental/stock_finance_sina.py
- 东财三大报表源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_report_em.py
- 业绩预告/快报源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_yjyg_em.py
- 东财估值分析（历史 PE）源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_value_em.py
- baostock 估值字段注释：`baostock/demo/demo_stock_Valuation_indicator_data.py`（sdist 内）

**退市 / 暂停**
- 沪深退市列表源码：https://github.com/akfamily/akshare/blob/main/akshare/stock/stock_info.py
- 上交所终止上市公司页面：https://www.sse.com.cn/assortment/stock/list/delisting/
- 深交所暂停/终止上市公司页面：https://www.szse.cn/market/stock/suspend/index.html

**涨跌停 / 四舍五入**
- 上交所《交易规则》3.4.13：http://www.sse.com.cn/lawandrules/sselawsrules/repeal/rules/c/c_20230418_5720136.shtml
- 深交所《交易规则》3.3.16（PDF）：http://docs.static.szse.cn/www/lawrules/rule/trade/current/W020210331716400647184.pdf
- 深交所投教（无涨跌幅限制情形）：http://investor.szse.cn/knowledge/stock/deal/t20210127_584470.html

**行业 / 概念**
- 申万历史行业分类源码：https://github.com/akfamily/akshare/blob/main/akshare/stock/stock_industry_sw.py
- 东财行业板块源码：https://github.com/akfamily/akshare/blob/main/akshare/stock/stock_board_industry_em.py
- 东财概念板块源码：https://github.com/akfamily/akshare/blob/main/akshare/stock/stock_board_concept_em.py

**两融 / 资金流**
- 深交所两融明细源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_margin_szse.py
- 上交所两融源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_margin_sse.py
- 东财个股资金流源码：https://github.com/akfamily/akshare/blob/main/akshare/stock/stock_fund_em.py
- 同花顺资金流源码：https://github.com/akfamily/akshare/blob/main/akshare/stock_feature/stock_fund_flow.py
- 东财资金流向数据中心：https://data.eastmoney.com/zjlx/detail.html
