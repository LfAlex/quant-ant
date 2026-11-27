# VOL/MACD 配色与 Sequoia-X 策略迁移

## Context

当前自定义 `BACKEND_VOL` 和 `BACKEND_MACD` 只声明了 `type: "bar"`，没有提供动态样式回调，因此 KLineCharts 使用 `noChangeColor`，成交量和 MACD 柱均呈灰色。

同时，需要将 [sngyai/Sequoia-X](https://github.com/sngyai/Sequoia-X) 的内置策略迁移到本系统并实际发起回测。外部项目包含 6 个可历史回测的量价策略，以及 1 个依赖近 7 日定增公告的监控策略。迁移必须保留原规则边界，不能改变系统已有同名或近似策略的语义，也不能在缺少历史公告时点数据时伪造回测。

## 一、修复 VOL/MACD 红绿着色

修改 `web/src/components/StockKLineChart.jsx`：

- 为 `BACKEND_VOL` 的柱图增加 `baseValue: 0` 和 `styles` 回调。
  - 当根 K 线 `close > open`：红色 `UP`。
  - `close < open`：绿色 `DOWN`。
  - 平盘或 K 线数据缺失：灰色。
- 为 `BACKEND_MACD` 的柱图增加同样的动态样式入口。
  - `macd > 0` 红色，`macd < 0` 绿色，零值或缺失灰色。
  - 当前 MACD 较前值为空心柱，下降或相等为实心柱，与 KLineCharts 内置 MACD 表现一致。
- 将颜色判断保留为可独立测试的函数；不修改后端指标数值和前端数据映射。

在 `web/src/components/StockKLineChart.test.js` 增加上涨、下跌、平盘、缺失，以及 MACD 正负、增减、零值和首根数据测试。

## 二、按原规则新增 Sequoia-X 因子

新增 `quant/factor/factors/sequoia.py`，不复用或修改口径不同的 `technical_patterns.py` 旧因子。全部通过现有 `register_factor_decorator` 注册，输出日期 × 股票面板；窗口不足和输入不可判定保持 NaN，不能写成 0。

价格使用本系统点-in-time 前复权 OHLC，成交量和成交额使用原始值。新增 6 个事件因子：

| 因子 | 保留的 Sequoia-X 规则 |
| --- | --- |
| `sequoia_turtle_breakout` | 今收 > 前 20 日最高价；成交额 > 1 亿；今收 > 今开且 > 昨收 |
| `sequoia_ma_volume` | 昨日 MA5 < MA20、今日 MA5 > MA20；今量 > 含今日 20 日均量 × 1.5 |
| `sequoia_high_tight_flag` | 40 日高低比 > 1.6；10 日高低比 < 1.15；low10 ≥ high40 × 0.8；今量 < 前 20 日均量 × 0.6 |
| `sequoia_limit_up_shakeout` | 昨收 ≥ 前收 × 1.095；今日收阴；今量 > 昨量 × 2；今低 ≥ 昨收 |
| `sequoia_uptrend_limit_down` | 昨日 MA20 > MA60；今收 ≤ 昨收 × 0.905；今量 > 含今日 20 日均量 × 2 |
| `sequoia_rps_breakout` | 120 日收益截面百分位 ≥ 0.90；今收 ≥ 120 日最高 high 的 0.90，最高价的 `min_periods=60` |

另新增原始 `circ_mv` 因子，仅用于 Turtle 候选按流通市值降序排名，不做预处理。其余策略使用各自二值事件因子排名，同分沿用现有股票代码稳定排序。

新增 `tests/test_sequoia.py`，以独立构造的行情样例验证：

- 窗口是否包含今日、严格大于/小于边界及预热 NaN。
- 每个条件的真/假分支和多条件交集。
- RPS 截面排名及 `min_periods=60`。
- 无当日 bar 时由现有技术因子掩码排除。
- 旧 `technical_patterns.py` 和旧策略配置不变。

## 三、创建本系统策略配置

在 `quant/strategy/factory.py` 增加 6 个独立配置，名称使用 `Sequoia-Turtle`、`Sequoia-MaVolume`、`Sequoia-HighTightFlag`、`Sequoia-LimitUpShakeout`、`Sequoia-UptrendLimitDown`、`Sequoia-RpsBreakout`，避免覆盖旧策略。

共同配置：

- 二值事件因子通过 `filters.factor_min = 1.0` 形成硬条件。
- Turtle 以 `circ_mv` 权重 1 排名；其余以各自事件因子权重 1 排名。
- `top_n=500`、`max_weight=1`、`turnover_cap=null`、`weighting=fixed`，在当前引擎上限内尽量保留全部候选；超过 500 只属于已知引擎约束。
- 原项目没有 ST、涨跌停和行业过滤，因此设置 `st=true`、`limit=true`，不增加市值或行业过滤。
- 仅保留 `suspend=false` 作为本系统可交易约束，并在 universe 文案中明确“含 ST/涨跌停、仅剔停牌”。实际成交仍由现有撮合器处理停牌和涨跌停，不能把信号等同于成交。
- 回测参数复用 factory 的 `_BACKTEST`：2019-01-01 至 2025-12-31、沪深 300、T1 开盘、佣金 0.0003、印花税 0.0005、滑点 0.001、初始资金 100 万。

不迁移 `PrivatePlacement` 为可回测策略：它是近 7 日定增公告监控，当前系统没有对应的历史公告时点面板。仅在最终结果中明确该边界，不使用当前公告回填历史。

## 四、注册、计算并发起回测

1. 执行 `scripts.bootstrap_factors --dry-run --json` 核对新增/升级计划，再正式注册因子。
2. 执行 `scripts.install_strategies --status draft` 幂等创建策略；稀有事件策略不因最新交易日无候选而被可满足性门禁拒绝，draft 不妨碍回测。
3. 使用 `scripts.recompute_factors --start 2019-01-01 --end 2025-12-31 --names ...` 仅计算本次新增因子，自动包含足够回看期；检查所有因子成功落盘。
4. 通过 `POST /api/backtest/run` 分别提交 6 个策略，显式传 `rebalance="daily"`，其余参数继承策略配置。日频形态不能使用 API 默认 monthly，否则会跳过大量信号。
5. 通过 `/api/backtest/runs` 和 `/api/backtest/{run_id}/report` 等待完成并记录 run ID、状态、收益、回撤、Sharpe、信号数、成交数和阻断情况。
6. 若零信号或零成交，先检查因子覆盖、过滤和交易规则，不将其直接解释为策略无效。结果表述为本系统组合与撮合口径下的迁移回测，不冒充原项目收益复刻。

## 五、验证与文档

- 前端：`npm test`、`npm run build`；浏览器检查日 K/周 K 的 VOL 红绿、平盘灰色、MACD 正负柱和空心/实心变化及控制台。
- 后端：运行新增测试、现有技术形态/策略工厂/回测相关测试，再运行完整 pytest 回归。
- 配置：验证 6 个配置通过 schema，Turtle 市值排序正确，旧配置哈希保持不变。
- 回测：抽样核对某日候选集、次日 T1 成交和报告参数，确认全部为 daily。
- 更新 `doc/系统功能及使用说明.md` 的 VOL/MACD 配色和新增 Sequoia-X 策略入口说明。

## 外部规则来源

- [Sequoia-X README](https://github.com/sngyai/Sequoia-X/blob/master/README.md)
- [策略实现目录](https://github.com/sngyai/Sequoia-X/tree/master/sequoia_x/strategy)
