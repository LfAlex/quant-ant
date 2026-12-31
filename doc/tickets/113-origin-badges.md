# 113: 来源标识（origin / last_editor / 全局徽标）

**What to build:** 服务端生成策略与因子的来源徽标：`AI 生成`、`AI 生成 · 人工已改`、`人工策略 · AI 调整`、`含 AI 因子`；AI 不能写来源字段，级联/回滚不改变 origin。

**Blocked by:** 92, 110

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计 10.5、落地 4.13：

- 字段已由票 92 加到 `strategy_config` 与 `factor_registry.source_type`。
- 徽标由服务端 `origin_badge` 驱动，前端不拼文案。
- 必须出现在策略列表/详情、因子列表/详情、持仓与调仓页、发布记录、审批单、报告导出。
- 列表支持按 `origin` / `has_ai_factor` 过滤。

## 改动点

1. 服务端 `origin_badge` 计算：基于 `origin`、`last_editor`、配置引用因子是否含 AI 因子。
2. 写入口：`save_strategy_config(source=...)` 与研究草稿包装函数；AI 写 `origin/last_editor` 被拒。
3. 级联只改因子版本，不改变 origin；回滚继承 origin。
4. 导出（CSV/报告）增加来源列。
5. 前端全局组件 `OriginBadge`，可在各页复用；点击展开溯源（项目、试验、模型、审批人、发布人）。

## 验收

- [x] 四种展示态映射正确
- [x] AI 无法写入来源字段（接口与数据层双重拒绝）
- [x] 级联后 origin 不变、last_editor 更新为 system
- [x] 回滚继承 origin
- [x] 列表可按 origin/has_ai_factor 过滤
- [x] 导出文件含来源列
- [x] 组件测试与 `ruff check` 通过

## 验收记录（2026-12-12）

- 新增 `quant/strategy/origin.py`：`origin_badge()` 四态映射（`AI 生成` / `AI 生成 · 人工已改` / `人工策略 · AI 调整` / `含 AI 因子`，纯人工返回 `None`）；`strategy_origin_payload()` 输出 `origin/last_editor/origin_badge/has_ai_factor/ai`；因子侧 `factor_origin_payload(source_type)`；`AI_READONLY_FIELDS` 圈定 AI 不可写字段。
- 写入口 `quant/strategy/store.py`：
  - `save_strategy_config(source=...)` 只接受 `manual/ai/system`；新版本链 `origin` 由首次 `source` 决定，已有链**始终继承最新版本 origin**；`last_editor` 随 `source` 取 `ai/system/manual`。
  - `source='system'`（级联）同时继承旧版本 `ai_campaign_id/ai_trial_id`，人工/AI 直接保存则清空 AI 指针。
  - `origin/last_editor/ai_*` 不是函数参数，数据层无法直接写；`StrategyConfig(extra="forbid")` 使配置体里带这些字段直接校验失败。
- 发布链路 `quant/research_ai/publish.py`：AI 发布改为 `origin=active.origin`（继承基线）、`last_editor='ai'`；`_active_row` 带回 origin/ai ids；回滚仍 `origin` 继承被回滚版本、`last_editor='manual'`。
- 因子级联 `quant/factor/lifecycle.py` 调 `save_strategy_config(..., source="system")`：只换因子版本，`origin` 不变、`last_editor='system'`。
- 透出：
  - `quant/api/repository.py`：策略列表/详情/保存/状态切换注入 `strategy_origin_payload`（按 `factor_registry.source_type='ai'` 计算 `has_ai_factor`）；`list_strategies` 支持 `origin/last_editor/has_ai_factor` 过滤；因子行/摘要注入 `factor_origin_payload`，`factors(origin=...)` 支持来源过滤；模拟组合列表/详情批量注入策略徽标（持仓/调仓页）。
  - `quant/api/app.py`：`GET /api/strategies` 新增 `origin/last_editor/has_ai_factor` 查询参数，`GET /api/factors` 新增 `origin`；`quant/api/schemas.py` 对应字段与 `source_type` 增加 `ai`。
  - `quant/api/routers/lab.py`：`GET /publish` 每行注入徽标（保留 `origin/last_editor/origin_badge/has_ai_factor/ai`）；`POST /publish/approvals` 返回审批单同时带策略徽标。
  - `quant/reporting/report.py` + `pdf.py`：周报/月报 JSON 的策略表现与因子排名带来源字段，PDF 策略表、因子表新增「来源」列。
- 前端：
  - 新增 `web/src/components/OriginBadge.jsx`：只渲染服务端 `origin_badge`，不按 origin 拼文案；有 `ai`/审批/发布信息时可展开「来源溯源」。
  - 接入策略列表（来源/含 AI 因子筛选）、历史版本、策略详情头部、因子列表与详情、模拟组合头部；`sourceTypeText` 增加 AI 因子标签；`origin_badge` 缺失时组件不渲染。
- 新增 `tests/test_origin_badges.py`（6 项，独立 schema `origin_badge_test`）：
  - 四态映射 + 纯人工为 None；配置体带 `origin/last_editor` 抛 `StrategyConfigError`、`save_strategy_config(origin=...)` 抛 `TypeError`、未知 `source` 抛 `ValueError`；`POST /api/strategies` 带 `origin` 返回 422。
  - 级联 v2 `origin` 继承、`last_editor='system'`、`ai_campaign_id/ai_trial_id` 继承；回滚生成的 v3 `origin` 继承被回滚版本、`last_editor='manual'`；`PgRepository` 列表 `origin/has_ai_factor/last_editor` 过滤与详情徽标、因子 `origin` 过滤。
- 回归：`test_origin_badges`（6）、`test_lab_publish_api`（6，含发布记录徽标断言）、`test_ticket39`、`test_ticket83`、`test_paper_portfolio`、`test_walk_forward`、`test_strategy_health`、`test_lab_api`、`test_ticket71_social_api`、`test_backend_cache`、`test_ticket25`、`test_ticket63_workbench`、`test_factor_versions` 全部通过；前端 `vitest run` 52 文件 394 项通过、`npm run build` 通过；改动文件 `ruff check`/`ruff format --check` 通过。

## 延后说明

- `ai` 字段目前只带 `campaign_id/trial_id`；按权限裁剪 campaign 细节（无研究权限只看到「AI 生成」）留给账号/权限细化时补。
- 设计提到的 CSV 导出目前不存在（只有 PDF/JSON 报告），来源列已加在现有导出；未来加 CSV 时直接复用 `origin_badge` 字段。
- 克隆策略按新版本链处理（人工克隆从 `manual` 起）；若产品希望克隆保留 AI 来源，需要在克隆入口显式传继承 origin。
