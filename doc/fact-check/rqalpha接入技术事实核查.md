# rqalpha 6.4.1 接入技术事实核查（A 股日频回测复用评估）

> 核查对象：`rqalpha==6.4.1`（git tag `release/6.4.1`，PyPI 2026-10-09 上传）
> 核查日期：2026-10-12（所有统计数据以此为时点）
> 方法说明：本会话 `web_search` API key 无效，全部证据改用 `curl` 抓取一手来源完成——GitHub `release/6.4.1` tag 源码（raw.githubusercontent / 目录树 API）、PyPI JSON API、GitHub REST API。**每条结论均附一手 URL；未附 URL 的陈述视同存疑。** 四个子代理的分主题核查笔记（含源码摘录与行号）落盘于 `research_tmp/rqalpha_agent_{data_input,matcher,output,license_activity}.md`，原始源码副本在 `research_tmp/src/`。

---

## 0. 四个必须先修正的前提（与原方案设想的差异）

| # | 原方案设想 | 事实核查结果 | 一手证据 |
|---|---|---|---|
| 0.1 | bundle 是 `.bcolz`/sqlite/parquet | **HDF5（.h5）**。4.0.0 起从 bcolz 迁移为 hdf5；6.4.1 源码中 bcolz 仅存在于 CHANGELOG 历史，无任何 `.py` 引用 | [CHANGELOG.rst L732](https://github.com/ricequant/rqalpha/blob/release/6.4.1/CHANGELOG.rst) |
| 0.2 | 6.4.1 有 persistence mod 落 hdf5 交易文件 | **主仓不存在 `rqalpha_mod_sys_persistence`**。7 个系统 mod 里没有它；PyPI `rqalpha-mod-sys-persistence` 404；GitHub 搜索 0 结果。h5py 只用于行情 bundle，与回测结果无关 | [mod/__init__.py L98](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/__init__.py#L98) |
| 0.3 | `from rqalpha.api import run/run_func` | **不存在**。入口在 `rqalpha/__init__.py`：`run_file/run_code/run_func`（`run(config)` 已标 Deprecated）。返回值为 `{"sys_analyser": result_dict}`，无顶层 trades/positions key | [rqalpha/__init__.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/__init__.py) |
| 0.4 | 许可证是 Apache 2.0 | **不是纯 Apache 2.0**。根 LICENSE 是「非商业 Apache 2.0 + 商业用途需米筐科技授权」双重许可；GitHub API 判定 `license.key="other"/spdx_id="NOASSERTION"`；PyPI/pyproject 标注 `Apache-2.0` 与实际 LICENSE 冲突，**以 LICENSE 文件为准** | [LICENSE](https://raw.githubusercontent.com/ricequant/rqalpha/release/6.4.1/LICENSE)，[repo API](https://api.github.com/repos/ricequant/rqalpha) |

另外：**PyPI 上没有 6.4.7**，最新发布即 6.4.1；GitHub 另有未发 release 的 tag `release/6.4.2`（2026-10-09）。若需 6.4.2 只能从 GitHub 源码安装（[tags](https://api.github.com/repos/ricequant/rqalpha/tags)、[releases](https://api.github.com/repos/ricequant/rqalpha/releases)）。

---

## 1. 数据输入机制

### 1.1 bundle 格式与目录结构
- 格式 = **HDF5**，非 bcolz/sqlite/parquet，无任何 parquet 迁移迹象。默认路径 `~/.rqalpha/bundle`。
- 目录内容（[data_source.py L96-142](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/data/base_data_source/data_source.py#L96-L142)）：`stocks.h5`、`indexes.h5`、`futures.h5`、`funds.h5`、`dividends.h5`、`split_factor.h5`、`ex_cum_factor.h5`、`yield_curve.h5`、`st_stock_days.h5`、`suspended_days.h5`、`trading_dates.npy`、`instruments.pk`、`future_info.json`、`share_transformation.json`。没有 bundle.bcolz，没有 config.json。
- 股票日线 H5 结构化数组字段（[storages.py L199-238](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/data/base_data_source/storages.py#L199-L238)）：`datetime(int)/open/close/high/low/volume/total_turnover` + 股票扩展 `limit_up/limit_down`；prev_close 由 DataProxy 从历史 bar 推导。

### 1.2 `rqalpha update_bundle` 的真实语义
- `update-bundle` = **调用 rqdatac API 增量更新本地 bundle**，需要 rqdatac（米筐付费数据）license，非下载预构建包（[cmds/bundle.py L70-105](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/cmds/bundle.py#L70-L105)）。
- 下载预构建月度包的命令是 `download-bundle`，CDN 为 `http://bundle.assets.ricequant.com/bundles_v4/rqbundle_YYYYMM.tar.bz2`（[cmds/bundle.py L108-162](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/cmds/bundle.py#L108-L162)）；`create-bundle` 全量生成。
- CLI：`-d/--data-bundle-path`（**没有 -b 参数**），命令注册为 click 组 `rqalpha.cmds.entry.cli`（[cmds/__init__.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/cmds/__init__.py)）。

### 1.3 官方文档「Mod 机制」与 data source / data proxy 接口
- 抽象契约是 `AbstractDataSource`（[interface.py L280 起](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/interface.py#L280)），docstring 明示"在扩展模块中通过 `env.set_data_source` 替换默认数据源"；方法面：`get_instruments / get_trading_calendars / get_yield_curve / get_dividend / get_split / get_bar / get_open_auction_bar / history_bars / available_data_range / ...`。
- `DataProxy` **不是多数据源聚合器**——只包装 1 个 data_source，未定义方法经 `__getattr__` 委托（[data_proxy.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/data/data_proxy.py)）；交易日历相关委托在 `TradingDatesMixin`。
- 6.4.1 里 `rqalpha/data/base_data_source.py` 已重构为包，`BaseDataSource` 通过 `register_day_bar_store / register_calendar_store / register_dividend_store / register_split_store / register_ex_factor_store / register_instruments` 组装本地 bundle（[data_source.py L68-172](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/data/base_data_source/data_source.py#L68-L172)）；底层 storage 抽象是 `AbstractDayBarStore/AbstractCalendarStore/AbstractDividendStore/AbstractSimpleFactorStore`（[storage_interface.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/data/base_data_source/storage_interface.py)）。
- Mod = 包级 `load_mod()` + `AbstractMod.start_up(env, mod_config)/tear_down(code, exc)`；加载时默认尝试 `rqalpha_mod_<name>`，可用 `lib` 指定路径（[mod/__init__.py L48-66](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/__init__.py#L48-L66)）。官方扩展点文档：[docs 数据源扩展](https://rqalpha.readthedocs.io/zh_CN/latest/development/data_source.html)（源码 [data_source.rst](https://github.com/ricequant/rqalpha/blob/release/6.4.1/docs/source/development/data_source.rst)）。
- 6.x 没有"4 个公开接口文件"的约定；注册点只有 `__config__` + `load_mod`。

### 1.4 关键判定：能否直接把自建 PG/Parquet 日线喂给 rqalpha？
**结论：可行，且这是官方一等公民扩展路径——但"只覆写 get_bar"不够。**
- 时序保证：`main.run` 先执行全部 mod 的 `start_up()`，之后才 `if not hasattr(env, "data_source"): env.set_data_source(BaseDataSource(...))`（[main.py L145-155](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/main.py#L145-L155)）——**mod 里 `env.set_data_source(自建类)` 先到先得，无需替换/破解主干**。
- 无法绕开的两条硬依赖链：
  1. 事件源 `SimulationEventSource.events()` 用 `data_proxy.get_trading_dates()` 产交易日序列 → 依赖 `get_trading_calendars()`；
  2. `InstrumentsMixin` 全部依赖 `get_instruments()`；
  3. `main._adjust_start_date` 必调 `available_data_range(frequency)`（[main.py L50-64](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/main.py#L50-L64)）。
- **最小自足实现面**（从零继承 `AbstractDataSource`，完全不触碰 register_* 协议与 bundle 目录）：`get_instruments()`、`get_trading_calendars()`（返回 `{TRADING_CALENDAR_TYPE.CN_STOCK: DatetimeIndex}`）、`get_bar()`、`history_bars()`、`available_data_range()`。
- `get_bar` 返回**普通 dict 或 numpy 结构化数组**即可（datetime 键可为 YYYYMMDD int）；rqalpha 自带 `BarObject` 包装（[data_proxy.py L173-182](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/data/data_proxy.py#L173-L182)）。`get_dividend/get_split` 初期可返回 None（DataProxy 透传，代价是无分红/除权语义）。
- CLI **没有 `--data-source` 开关**（选项全集见 [cmds/run.py L30-55](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/cmds/run.py#L30-L55)）；自定义数据源唯一官方通道 = mod 注册（`mod.<name>.enabled` + 可选 `lib`），无内置 `BaseDataSource.get_bar` 外覆写点之外的黑客路径。
- 参考实现：官方 tushare demo「50 行接入自有行情」（[docs/source/development/data_source.rst L256-513](https://github.com/ricequant/rqalpha/blob/release/6.4.1/docs/source/development/data_source.rst#L256-L513)，配套仓库 ricequant/rqalpha-mod-tushare）；社区从零继承 AbstractDataSource 的活例 nange/rqalpha-futu-datasource（本地副本 `research_tmp/rqalpha-futu-datasource-main/`，实现式 datasource.py 在 `src/rqalpha_futu_datasource/datasource.py`）。

---

## 2. 撮合器对 A 股规则的处理粒度

实现位置（6.4.1 为子包结构）：`rqalpha/mod/rqalpha_mod_sys_simulation/`（mod.py / simulation_broker.py / signal_broker.py / simulation_event_source.py / slippage.py / matcher/{base,bar_matcher,tick_matcher,signal_matcher}.py）。默认撮合类 **`DefaultBarMatcher`**（非 tick 频率一律用它，[simulation_broker.py L67-79](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_simulation/simulation_broker.py#L67-L79)）；**不存在**旧版的 `matcher.py`/`daily_bar_matcher.py`。

| A 股规则 | 内置/可配置？ | 实现位置与机制 | 一手 URL |
|---|---|---|---|
| 涨跌停买不进/卖不出 | ✅ 内置，`mod.sys_simulation.price_limit`（默认 True）可关 | 撮合期校验：读出 `bar.limit_up/limit_down`（经 BarDictPriceBoard）后 `reaches_limit()`（buy 看涨停、sell 看跌停，含 tick_size 容差）。**市价单撞板 → OrderRejected；限价单撞板 → OrderNotMatchable 保留待下轮**。**成交价不 clamp**。与 is_st 无关。另有下单前 PriceValidator 拒超限价挂单 | [matcher/base.py L203-218](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_simulation/matcher/base.py#L203-L218)，[utils/price_limits.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/utils/price_limits.py)，[bar_dict_price_board.py L35-39](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/data/bar_dict_price_board.py#L35-L39) |
| T+1 当日买入不可卖 | ✅ 内置（`mod.sys_accounts.stock_t1`，默认生效） | **在账户/持仓层而非撮合层**：买方向成交后 `_non_closable += 量`，`closable = 总量 − 挂单 − _non_closable`；PositionValidator 校验可卖量；次日 before_trading 清零。**按品种 `instrument.market_tplus` 判定**（A 股=1、公募基金=0），非全品种统一 | [position_model.py L61/118-124/175-177](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_accounts/position_model.py#L118)，[instrument.py L137-142](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/model/instrument.py#L137-L142) |
| 停牌 | ✅ 双层内置 | ① 下单前 `IsTradingValidator` 用 `data_proxy.is_suspended`（suspended_days.h5）拒单；② 撮合层 `inactive_limit=True`（默认）时当日 bar volume==0 → OrderCancelled。停牌日 get_bar 返回 None → BAR 照常驱动行情为 NANDict | [is_trading_validator.py L39-44](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_risk/validators/is_trading_validator.py#L39-L44)，[bar_matcher.py L84-89](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_simulation/matcher/bar_matcher.py#L84-L89) |
| 分红/送股/除权除息 | ✅ 内置**自动调价+调仓+现金到账**（非只调价） | StockPosition.before_trading → 除息日 `_handle_dividend_book_closure`（avg_price/last_price 减每股分红，现金按 payable_date 排队入账或 `dividend_reinvestment=True` 自动再投）；送股 `_handle_split`（价÷ratio、量×ratio，不足一股四舍五入）。**前提：data source 的 get_dividend/get_split 返回数据** | [position_model.py L165-171 / 258-345](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_accounts/position_model.py#L258) |
| 退市强平 | ⚠️ 撮合器**无**"最后交易日强平"；内置的是**结算期处理**：退市日结算时 try `get_share_transformation`（吸收合并换代码，按 conversion_ratio 建 successor 仓），否则 `cash_return_by_stock_delisted=True`（默认）→ **按市值返还现金、持仓清零** | 期货另有到期日按 last_price 强制平仓（position.py 结算段） | [position_model.py L191-235](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_accounts/position_model.py#L191-L235) |
| 单 bar 价假设 | ✅ 内置三选一 | `matching_type`：`current_bar`=当日 bar **close**（默认）、`vwap`=turnover/volume、`next_bar`=**下一 bar open**。**关键坑：`frequency=='1d'` 时 `next_bar` 被官方强制回退为 current_bar 并告警** → 日频只有 current_bar/vwap。限价单仅与**单点成交价**比较（超价不成交），**不做 high/low 区间判定** | [bar_matcher.py L20-46](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_simulation/matcher/bar_matcher.py#L20-L46)，[simulation/mod.py L60-63](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_simulation/mod.py#L60-L63)，[matcher/base.py L204-206](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_simulation/matcher/base.py#L204-L206) |
| 手续费/印花税/最低佣金 | ✅ 内置可配 | 股票佣金 0.0008×multiplier，最低 5 元（`stock_min_commission`）；印花税卖出单边 CS 收 0.0005（`pit_tax` 模式下 2023-08-28 前 0.001）；配置键 `mod.sys_transaction_cost.{stock_commission_multiplier, tax_multiplier, stock_min_commission, etf_commission}`；滑点默认 PriceRatioSlippage、slippage=0 | [deciders.py L29/71-118](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_transaction_cost/deciders.py#L71-L118)，[transaction_cost/__init__.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_transaction_cost/__init__.py) |
| 自定义撮合 | ✅ 官方扩展点 | `SimulationBroker.register_matcher(instrument_type, AbstractMatcher 子类)`；接口仅 `match(account, order, open_auction)/update(event)`；更彻底可 `env.set_broker` 整体换 Broker；滑点继承 `BaseSlippage` | [simulation_broker.py L81-82](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_simulation/simulation_broker.py#L81-L82)，[matcher/base.py L18-23](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_simulation/matcher/base.py#L18-L23) |

**日频时间线（重要语义）**：BAR 事件在当日 **15:00** 触发 handle_bar（[simulation_event_source.py L37-38/92-104](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_simulation/simulation_event_source.py#L92-L104)）；current_bar/vwap 下 `_match_immediately=True` → **T 日下单即按 T 日收盘价成交**（非 T+1 成交）；结算事件在次日 BEFORE_TRADING 前补发（[executor.py L56-79](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/core/executor.py#L56-L79)）。"T+1"仅指买入次日才可卖。

**小结**：涨跌停、T+1、停牌、分红送股、退市返还、佣金印花税——**六项均内置可配，不需要自写 mod**。需要自写的只有：官方语义之外的成交假设（次日开盘成交、high/low 区间限价成交、真实盘口撮合），以及自建数据源本身。

---

## 3. 回测交易明细的获取

### 3.1 日志
- 默认（info 级）**不逐笔打印** ORDER/CREATION/成交：订单成交走事件总线（`EVENT.ORDER_CREATION_PASS/TRADE`），但无打印 handler；sys_analyser 只收集不打印。`user_log` 恒 DEBUG（[main.py L323-340](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/main.py#L323-L340)，[logger.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/utils/logger.py)）。CLI `-l/--log-level`、`--log-file` 由 `extra.log_file` 落盘。

### 3.2 "persistence mod（hdf5）"——6.4.1 中不存在（修正 0.2）
- 无 `mod__sys_persistence` 配置、无 hdf5 结果文件、无 trades/shares/pnl 数据集。真实结果通道是 **sys_analyser mod**：
  - 配置（[analyser/__init__.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_analyser/__init__.py)）：`record=True`、`output_file`（`-o`，pickle 格式完整 result_dict）、`report_save_path`（`--report <目录>`，**必填目录**，输出每表一个 CSV + openpyxl 写的 XLSX 汇总，**无 PDF、无自动文件名**）、`plot/plot_save_file`（matplotlib，png）。
  - result_dict 结构（[analyser/mod.py L585-719](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/mod/rqalpha_mod_sys_analyser/mod.py#L585-L719)）：`summary`（total_returns/annualized_returns/alpha/beta/sharpe/max_drawdown/var/win_rate/turnover…，由 rqrisk 计算）、`trades`（列：datetime/trading_datetime/order_book_id/symbol/side/position_effect/exec_id/tax/commission/last_quantity/last_price/order_id/transaction_cost）、`portfolio`（cash/total_value/market_value/unit_net_value/units，**即每日净值现金**）、`stock_positions`（order_book_id/symbol/date/quantity/last_price/avg_price/market_value）、`stock_account`、`benchmark_portfolio`、`positions_weight`、`plots`、`pressure_test`。

### 3.3 API 程序化获取
- 入口：`from rqalpha import run_file, run_code, run_func`（[rqalpha/__init__.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/__init__.py)）。返回 `{"sys_analyser": result_dict}`（ModHandler.tear_down 按 mod 名聚合）。
- ⚠️ **坑**：`main.run` 的 finally 里 `cleanup_resources` 将 `Environment._env=None`（[main.py L301-307](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/main.py#L301-L307)）→ **回测返回后再调 `Environment.get_instance()/get_position()` 会抛 EnvironmentNotInitialized**。逐笔 `get_position()` 仅在策略运行中有效；运行中逐笔成交可用已导出的 `subscribe_event(EVENT.TRADE, handler)`（handler(context, event)，`event.trade` 为 Trade 对象，字段见 [model/trade.py](https://github.com/ricequant/rqalpha/blob/release/6.4.1/rqalpha/model/trade.py)），`get_account` 不是导出 API（只有 `get_position(s)`）。
- **逐笔对账结论：完全不需要解析 HDF5**。(a) 每笔成交 = `result["sys_analyser"]["trades"]` 或 `-o` pickle / `--report` 的 trades.csv；(b) 每日持仓 = `stock_positions`；(c) 每日净值现金 = `portfolio`/`stock_account`。

---

## 4. 许可证与 Python 3.12 兼容（含依赖分叉）

### 4.1 许可证（⚠️ 方案合规第一风险）
- 实际许可 = **非商业用途 Apache 2.0；商业用途需米筐科技书面授权**（"个人出于任何商业目的，或法人/其他组织出于任何目的"均须授权）。以根 [LICENSE](https://raw.githubusercontent.com/ricequant/rqalpha/release/6.4.1/LICENSE) 为准。
- 元数据冲突：`pyproject.toml` `license={text="Apache-2.0"}`、PyPI `info.license="Apache-2.0"`（[pypi 6.4.1 json](https://pypi.org/pypi/rqalpha/6.4.1/json)），但 GitHub API 判为 `NOASSERTION`，且 PyPI classifiers **不含任何 License :: OSI 条目**。若本系统属法人组织或商业用途，直接复用 rqalpha 存在合规风险，需评估联系 public@ricequant.com。

### 4.2 Python 3.12
- 官方支持：`requires-python=">=3.8"`，classifiers 明确列出 **3.8~3.14**（[pyproject.toml](https://raw.githubusercontent.com/ricequant/rqalpha/release/6.4.1/pyproject.toml)）。3.12 支持由 PR [#838](https://github.com/ricequant/rqalpha/pull/838)/[#842](https://github.com/ricequant/rqalpha/pull/842)（2024-01 合并，需求 issue [#834](https://github.com/ricequant/rqalpha/issues/834)）落地。
- **bcolz 坑不存在**：bcolz 4.0.0 已移除，故"py3.12 装不上 bcolz"是历史问题（3.x 时代 issue #414/#406，均已关闭）。

### 4.3 numpy/pandas 依赖分叉（"numpy>=2.0 且 py>=3.12"核实结果）
- **成立**。6.4.1 依赖为环境条件式：
  - `numpy<2.0.0; python_version<="3.11"`
  - `numpy>=2.0.0; python_version>="3.12"`
  - `pandas>=1.0.5,<3.0.0`
- 出处：commit `06f8bb12`（2025-08-08，"update numpy version if python_version>=3.12"）= PR [#932](https://github.com/ricequant/rqalpha/pull/932)；**首次进入 release 5.6.2**（5.6.1 仍是单条件 `numpy<2.0.0`，5.4.0 及更早无约束）。
- 注意：master/6.4.2 已放宽 pandas 到 `<4.0.0`。若自建 PG/Parquet 管线依赖特定 numpy/pandas 版本（如 numpy1 生态），py3.12 下装 rqalpha 会强制 numpy2 ——需在方案里显式处理。

---

## 5. 活跃度与已知坑（查询日 2026-10-12）

| 指标 | 值 | 端点 |
|---|---|---|
| stars / forks | 6,820 / 1,792 | [repo API](https://api.github.com/repos/ricequant/rqalpha) |
| open issues（含 PR）/ 纯 issue | 32 / 27 | 同上 / [search API](https://api.github.com/search/issues?q=repo:ricequant/rqalpha+is:issue+is:open) |
| 最新 release | `release/6.4.1`（2026-10-09 06:33Z） | [releases API](https://api.github.com/repos/ricequant/rqalpha/releases) |
| 最新 tag / 最近 commit | `release/6.4.2`；master `284b78a1` 2026-10-09 | [tags API](https://api.github.com/repos/ricequant/rqalpha/tags) |
| 近 13 月 commits/月 | 7/19/5/13/6/9/19/8/8/12/6/21/3（持续活跃，官方按月发版） | 本地 git 统计（rqalpha-git） |
| 总 commits | 3,785（首 commit 2016-07） | 本地 git |

**自建数据源相关 open 问题**（最可能踩的坑）：
- [#917](https://github.com/ricequant/rqalpha/issues/917)「本地自有数据回测使用 benchmark 报错」（open, 2025-04-07）
- PR [#1029](https://github.com/ricequant/rqalpha/pull/1029)「fix(analyser): 兼容自定义数据源返回 DataFrame 的 benchmark 行情」（open, 2026-08-18）
- [#506](https://github.com/ricequant/rqalpha/issues/506)「增加更新 bundle 的函数入口」（open, 自 2020）
- 历史关闭：update_bundle 失败类 #448/#233/#308（bcolz 时代，与 6.x 不对应）。
- **结论：接入自建数据源 + 配置 benchmark 是已知未堵死的坑**（若不需要 benchmark 可回避）。

**社区动态**：可视化类 PR #886/#890 悬置 2 年+未合并（非核心诉求合入慢）；未发现第三方活跃 fork 接管维护；主仓 ricequant/rqalpha 仍是唯一维护源且高频发版。

---

## 6. 替代评估：对接断点清单与客观成本对比（不做裁决）

### 6.1 rqalpha 对接断点清单（自建 A 股日频 + rqalpha 6.4.1 的完整工作量面）

| 断点 | 内容 | 工作量与风险 | 证据 |
|---|---|---|---|
| B1 数据源 mod | 从零實現 `AbstractDataSource` 子类：PG/Parquet 读日线 → `get_bar/history_bars`；`get_instruments`（含 listed/de_listed/market_tplus 字段）；`get_trading_calendars`（CN_STOCK DatetimeIndex）；`available_data_range` | 有官方 50 行 tushare 样板与社区 futu 实现可抄；中等工作量（数百行），风险低 | §1.4 |
| B2 分红/除权数据 | `get_dividend/get_split` 可选：不供则无除权调仓语义（仅"不复权价成交"），评估策略是否可接受 | 可推迟，但股息再投/送股类策略不可跳过 | §2 |
| B3 日频成交假设 | 官方日频**只有 current_bar(close)/vwap**；如需"T 信号→次日开盘成交"或限价 high/low 区间判定，必须自写 `AbstractMatcher` 并 `register_matcher` | 官方扩展点现成，~100-200 行；若接受当日收盘成交则零成本 | §2 |
| B4 benchmark | 自定义数据源 + benchmark 存在 open issue/PR（#917/#1029），需绕行或自测 | 设置 benchmark 时需验证；不设 benchmark 时零成本 | §5 |
| B5 结果对账 | 直接读 `run_*` 返回 dict（sys_analyser）或 `-o` pickle/`--report` CSV；注意退出后 Environment 被清 | 零成本 | §3.3 |
| B6 许可证 | 商业/法人用途需米筐授权 | **非工程成本，但可能一票否决 rqalpha 的一切用法**（含仅做交叉验证） | §4.1 |

### 6.2 三种架构的客观成本项对比

| 成本项 | A. 自研事件循环 + rqalpha 跑通生产 | B. 自研事件循环 + rqalpha 仅交叉验证 | C. 完全自研 + rqalpha 做对照 |
|---|---|---|---|
| 一次性工程投入 | 数据源 mod（B1）+ 可选 matcher（B3）≈ 数百行 | 自研全套撮合（涨跌停/停牌/T+1/分红送股/退市/税费/结算时序）≈ **数千行，且需独立验证每个规则的边界 case** + 仍要写 B1 供交叉验证 | C 的对照侧 ≈ B 的交叉验证配置；自研侧全额投入 |
| A 股规则正确性风险 | 涨跌停/T+1/停牌/分红除权/退市/税费 **六项复用官方已测实现**（§2），风险集中到自己可控的 B1/B3 | 全部规则自研，其中分红除权与退市是历史最高 bug 密度区（官方多次修复，见 CHANGELOG 5.4.1/6.4.0 修复拆分与代码转换） | 同 B，且还多一份对照差异排查成本 |
| 语义控制力 | 受官方语义约束：日频无 next_bar、限价单点判定、退市按结算返还（§2 全表） | 完全自由（需要什么实现什么） | 完全自由 |
| 验证价值（rqalpha 侧） | 全量生产结果即 rqalpha 结果 | 交叉验证需要两套系统输入输出严格对齐（同一 bar、同一税费、同一成交价假设），否则差异不可解释——对齐本身有隐性成本 | 对照仅为抽查性质，验证强度低于 B |
| 维护漂移 | 跟随 rqalpha 升级（官方按月发版，6.4.x 接口有 breaking changes：见 CHANGELOG 6.4.1「HistoryBars 首参改 id_or_ins」等） | 只需在 rqalpha 仅做验证时保持 B1 | 同 B |
| 许可证暴露 | rqalpha 承载生产路径，商用必须授权 | rqalpha 仅内部验证——**但 LICENSE 对"商业目的/法人目的"同样适用**，不会因用途变验证而免责 | 同 B |

### 6.3 客观依据小结（不裁决）
1. 若方案目标是**日频、当日收盘价成交、规则保真优先**：rqalpha 覆盖了 A 股回测中 bug 密度最高、最耗时的 6 项规则且有维护者持续修 bug（§2 全表 + §5 活跃度），A 架构的一次性投入仅几百行且官方样板齐全（B1 低风险）；主要不确定项是 B6 许可证与 B4 benchmark。
2. 若方案**必须**满足 rqalpha 不提供的语义（次日开盘成交、盘口级限价、自定义退市处理），A 架构必须叠加自写 matcher（B3，官方扩展点），A 的"规则免费"红利缩小但仍保留其余 5 项。
3. B/C 架构的工程投入主体是**自研撮合+持仓结算+公司行为**，这部分恰好是 rqalpha 已验证多年的部分；B 的交叉验证价值受"两套系统语义严格对齐"的隐性成本制约，C 的对照验证价值最弱但完全不触 rqalpha 的运行时。
4. 决定性的非工程变量：**许可证**（B6）。若项目属法人/商业用途，三套架构里凡运行 rqalpha 的部分均需米筐授权；若无法获授权，则只剩"自研生产 + 自研对照"或"仅以合规方式参考其测试数据"的路径。此点应在选型前先向米筐确认，而不是工程上绕。

---

## 附：一手来源 URL 索引

- 仓库总览：https://github.com/ricequant/rqalpha （API: https://api.github.com/repos/ricequant/rqalpha；tree: https://api.github.com/repos/ricequant/rqalpha/git/trees/release/6.4.1?recursive=1）
- LICENSE：https://raw.githubusercontent.com/ricequant/rqalpha/release/6.4.1/LICENSE
- pyproject.toml（依赖/numpy 分叉）：https://raw.githubusercontent.com/ricequant/rqalpha/release/6.4.1/pyproject.toml
- CHANGELOG（bcolz→hdf5、py3.12、5.6.2）：https://github.com/ricequant/rqalpha/blob/release/6.4.1/CHANGELOG.rst
- PyPI：https://pypi.org/pypi/rqalpha/json （6.4.1 专页 https://pypi.org/pypi/rqalpha/6.4.1/json）
- 数据源/存储：data_source.py / storages.py / storage_interface.py / data_proxy.py（`rqalpha/data/...`，release/6.4.1）
- bundle/CLI：cmds/bundle.py、cmds/run.py、cmds/__init__.py（`rqalpha/cmds/...`）
- Mod 机制：mod/__init__.py、mod_config.yml、docs/source/development/mod.rst → 在线阅读 https://rqalpha.readthedocs.io/zh_CN/latest/development/mod.html
- 数据源扩展官方文档：docs/source/development/data_source.rst → https://rqalpha.readthedocs.io/zh_CN/latest/development/data_source.html
- 撮合体系：mod/rqalpha_mod_sys_simulation/{mod.py, simulation_broker.py, simulation_event_source.py, slippage.py, matcher/*.py}
- A 股规则细节：utils/price_limits.py、mod/rqalpha_mod_sys_accounts/position_model.py、mod/rqalpha_mod_sys_risk/validators/{is_trading,price,cash}_validator.py、mod/rqalpha_mod_sys_transaction_cost/{mod.py,deciders.py}
- 结果/分析：mod/rqalpha_mod_sys_analyser/{mod.py,__init__.py,report/report.py}、rqalpha/__init__.py、rqalpha/main.py、rqalpha/model/trade.py、rqalpha/core/events.py
- 关键 issue/PR：#506、#834、#917、#932（numpy 分叉出处 commit 06f8bb12）、#1029、#1039、#940、#448、#596

> 本核查的工作笔记（含源码摘录+行号）: `research_tmp/rqalpha_agent_data_input.md`、`research_tmp/rqalpha_agent_matcher.md`、`research_tmp/rqalpha_agent_output.md`、`research_tmp/rqalpha_agent_license_activity.md`；源码副本 `research_tmp/src/`；tag 完整源码树本地副本 `research_tmp/rqalpha-release-6.4.1/`（另含社区例子 `rqalpha-futu-datasource-main/`、`rqalpha-mod-tushare-master/`、`rqalpha-mod-rqdata-master/`）。
