# 83: 参数中心与策略库（手册 §35.6）

**What to build:**
1. `quant/strategy/params.py`：战法阈值单一来源（均线容差、缩量倍数、张开度阈值、R 倍数、ATR 系数等），JSON 配置只引用键名；加载时校验未知键与缺省。
2. `StrategyConfig` 扩展 `entry_timing`/`auto_grade`/`required_fields`，带默认值向后兼容。
3. 策略库页面：按 A/B/C 分级展示 53 条战法的 supported/degraded/not_supported、数据依赖、参数、最近回测摘要。
4. 因子目录页补 `rule_version`/`data_missing_flags`。

**Blocked by:** 78, 79, 80, 81

**Status:** done

- [x] 参数单一来源：改动阈值只改一处，配置校验拒绝未知键
- [x] 策略库 API + 页面可浏览 53 条战法，分级与降级原因可见
- [x] 前端测试 + 浏览器验证
- [x] `ruff check` 通过

## 执行记录（2026-12-05）

### 后端

- `quant/strategy/params.py`：28 个参数键（RPS 阈值、k_v、布林带宽、情绪门控、ATR 止损倍数、结构缓冲、箱体窗口/容差、背离面积比、d_max、冷却、风险预算、最小交易单位）。`resolve_params()` 合并默认值与覆盖值，未知键/非数值抛 `ValueError`，`None` 视为缺省。
- `quant/strategy/config.py`：`StrategyConfig` 新增 `entry_timing`（默认 `close_next_open`）、`auto_grade`、`required_fields`、`params`；`params` 在模型校验中走 `resolve_params`；`to_dict()` 对默认值字段整体剔除，既有配置 `config_hash` 不变。
- `quant/strategy/library.py`：53 条战法目录（S01–S53），每条含分级、状态、信号因子、出厂配置、参数键、数据依赖、所需字段、入场时点、降级原因与说明；`build_library_payload()` 合并同名策略的最新版本与首次回测摘要。汇总：A 13 / B 28 / C 12，可用 12 / 降级 7 / 未支持 34。
- `quant/api`：新增 `GET /api/strategy-library`、`GET /api/strategy/params`；`FactorSummary` 与因子行/摘要新增 `rule_version`、`data_missing_flags`。
- `scripts/migrate_strategy_library_20261205.sql`：注册“战法库”菜单（策略研究分组），授权 super_admin 与 default 角色。

### 前端

- 新增 `web/src/pages/StrategyLibraryPage.jsx`：汇总卡片、分级/状态/关键词筛选、可展开表格（评级、状态与降级原因、入场时点、依赖字段、信号因子、参数键、关联配置、说明、最近回测）。
- `web/src/App.jsx`：新增 `/strategy-library` 路由与“战法库”导航兜底项。
- `web/src/pages/FactorsPage.jsx`：因子表新增“规则版本”“缺失数据”列。

### 验证

- `tests/test_ticket83.py`：12 项，覆盖参数默认/覆盖/未知键/非数值、配置默认值与哈希稳定、53 条唯一性与一致性（配置 ∈ 出厂配置、因子已注册、参数键 ∈ 参数中心）、负载合并、两个 API 端点、因子行/摘要元数据。
- 回归：ticket 21/25/31/36/81/82 + config/sequoia/strategy_health/walk_forward/paper/exit_rules/structure/divergence/emotion，共 194 项通过；`ruff check quant tests` 通过。
- 前端：`StrategyLibraryPage.test.jsx`（7 项）+ `FactorsPage.test.js`（9 项）通过。
- 浏览器复核：战法库页面显示 53 条、汇总 53/12/7/34 与 A13/B28/C12、参数中心 28 项；搜索 S19 后仅剩一条，展开可见 `收盘信号次日开盘`、`qfq_close…`、`s19_pullback_signal`；S01/S22 回测摘要正确显示。因子目录搜索 s37 可见规则版本 `v3.1` 与缺失数据 `cyq90`。
- 因子 bootstrap 更新 4 个降级因子 metadata（s10/s15/s35/s37），修正数据库旧元数据导致的 `rule_version` 回退。
