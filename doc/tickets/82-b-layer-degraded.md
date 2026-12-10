# 82: B 层日线降级战法（S10/S15/S35/S37）

**What to build:** 4 个降级信号因子 + 配置：
- `s10_second_wave`：首板后 1—5 日回调不破首板最低、缩量、再起突破首板最高（日线近似二波）；
- `s15_n_pattern`：复用 `n_pattern`（票 74）；
- `s35_dow_confirm`：日线高低点递进（摆动点确认）+ 放量突破前高；
- `s37_chip_concentration`：用 `close/amount/volume` 近似筹码集中度（无 cyq90 数据时输出 NaN），并标注 `degraded: chip_data_missing`。
所有输出 `metadata.degraded=true` 与 `data_missing_flags`；不得进入模拟组合默认跟随。

**Blocked by:** 74

**Status:** done

- [x] 4 因子注册可算，降级标注在 API/报告中可见
- [x] `s37` 在无筹码数据时明确 NaN + flag，不伪造数值
- [x] 4 配置回测跑通，报告含 `degraded` 字段
- [x] `ruff check` 通过

## 执行记录

### 因子（`quant/factor/factors/war_degraded.py`）
- `s10_second_wave` / `s15_n_pattern` 复用 `structure.n_pattern`；`n_pattern` 新增 `kv_max` 参数（默认 1.0，不改变票 74 行为），S10 收紧到 0.8。
- `s35_dow_confirm`：k=2 摆动点确认后取最近两次摆动高/低点，要求高点、低点同时抬高，且 `close > 最近摆动高 + 0.5×ATR14`、`k_v>1.5`；摆动点不足两次输出 NaN。修复了"上一次摆动"只在确认日成立的问题——现在比较关系持续到下一新摆动出现，突破日不必与确认日重合。
- `s37_chip_concentration`：无 CYQ90 数据源，返回与收盘面板同形的全 NaN，不合成筹码值。
- 四个因子 `metadata` 均含 `degraded=true`、`degraded_reason`（S10/S15/S35=`daily_only_approximation`，S37=`chip_data_missing`）。

### 策略与报告
- `StrategyConfig` 新增 `degraded` / `degraded_reason`；`ConfigurableStrategy.degraded_factor_flags()` 从因子注册表读取引用因子的降级标记。
- `StrategyBacktestResult` 新增 `degraded` / `degraded_reasons` / `degraded_factors`，`to_dict` 一并输出；S37 全 NaN 面板经 `missing_factor_flags` 记入 `data_missing_flags`。
- 出厂配置 `S10龙回头` / `S15N字` / `S35道氏确认` / `S37筹码集中` 均带降级标记；`install_factory_configs` 对降级配置强制 `draft`。
- `rebuild_paper_portfolios` 过滤 `config.degraded`，降级策略不进入模拟组合默认跟随。
- 因子 API：`FactorSummary` 增加 `metadata`，`repository.factors()` 读取 `factor_registry.metadata`，创建/更新因子的 `RETURNING` 同步补齐该列。

### 验证
- `tests/test_ticket82.py`（18 项）：因子注册与降级元数据、S10 与 S15 缩量阈值差异、S35 正/负/NaN 用例、S37 全 NaN、4 配置校验、S10/S15/S35 回测报告降级字段、S37 缺失数据 flag、安装强制 draft（PG）、模拟组合排除降级策略（PG）。
- 真实面板（2025 全年，50 只主板，39 只有效）：S10=77 个信号、S15=86、S35=148、S37 全 NaN（0 个非空），S10 比 S15 更严符合预期。
- 本地 `factor_registry` 已 bootstrap 注册 4 因子，`PgRepository.factors()` 返回 `metadata.degraded=true`。
- 回归：`test_ticket31`（因子数 83→87）、`test_ticket21`（合成面板补充 4 因子）等 240+ 用例通过；`ruff check quant tests` 通过。
