# 114: 前端研究项目三页（列表 / 详情 / 候选详情）

**What to build:** 新增研究项目列表、项目详情、候选详情三个页面，覆盖运行状态、候选表、代级报告、配置 diff、净值与诊断下载；页面插入 `app_menu`，适配手机与 Pad。

**Blocked by:** 111, 113

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计 6 的前六个页面，本票做前三个；发布中心在票 115，因子升级/回填在票 117。

- 列表：名称、基线策略、状态、预算用量条、当前代、最近发布。
- 详情：运行卡（轮次/进度/暂停/停止）、候选表（指标、门禁标签、`defaulted_fields` 提示）、报告（代级 PBO、DSR 分布、失败原因聚类）。
- 候选详情：配置 diff、日收益曲线、相对基线差异、诊断 JSON、产物下载、`data_unavailable` 原因。

## 改动点

1. 路由与页面文件；`app_menu` 插入条目（沿用服务端菜单机制）。
2. 复用现有图表与表格组件；来源徽标用票 113 的全局组件。
3. DSR/PBO 展示必须同时显示 `n_trial/n_eff` 与“不可判定”，不能把 `None` 渲染成 0。
4. 运行卡操作按钮接 start/pause/stop，二次确认。
5. 响应式：窄屏表格横向滚动、运行卡堆叠，Pad 两列。

## 验收

- [x] 三个页面可从菜单进入，数据与 API 一致
- [x] 候选表展示门禁标签与 `defaulted_fields`
- [x] DSR/PBO 的 `n_trial/n_eff` 与不可判定状态正确展示
- [x] 候选详情可下载产物、查看 diff 与诊断
- [x] 手机与 Pad 宽度下无布局溢出
- [x] vitest + 浏览器实测通过

## 验收记录（2026-12-12）

- 后端补齐本票所需最小能力（`quant/api/routers/lab.py`）：
  - `GET /campaigns/{id}/diagnostics`：代级失败聚类、默认字段计数、数据不可用候选。
  - `GET /trials/{trial_id}/artifacts/{artifact_id}`：按 `data_dir/research` 白名单返回产物文件；越界路径 409 `ARTIFACT_MISSING`，错配试验 404 `ARTIFACT_NOT_FOUND`。
  - 报告候选补 `defaulted_fields`/`error_code`/`error_detail`；API 错误信封支持对象 `detail`。
- 前端三页：
  - `LabCampaignsPage`：名称/基线/状态/预算条（只渲染有预算的维度）/当前代/最近发布；总开关关闭时提示 `QUANT_RESEARCH_AI_ENABLED`。
  - `LabCampaignPage`：运行卡与代级报告（md 起两列）；启动/暂停/停止按状态启用并二次确认；N_trial/N_eff/PBO/样本判定，空值显示“不可判定”；DSR 分布对不可判定候选灰柱并单列；失败聚类展示 `DATA_INSUFFICIENT`、候选与默认字段；候选表含门禁、默认字段、指标摘要、失败原因；报告/诊断 JSON 下载。
  - `LabTrialPage`：配置 diff（逐层下钻、数组按叶子比较）、净值/日收益曲线（md 起两列）、相对基线收益与配置变更数、诊断、配置/诊断 JSON、产物下载；数据不可用时展示原因与产物空态；基线不可读时提示无法对比。
  - 菜单 `strategy.lab` → `/lab`，项目/候选详情沿用该菜单高亮与标签页权限；`scripts/migrate_lab_menu_20261212.sql` 已应用到本地库。
- 测试：
  - 新增 `labShared.test.js`、三页测试与导航/标签权限断言；全量 `npx vitest run` **56 文件 / 413 项通过**，`npm run build` 通过。
  - `tests/test_lab_api.py` 补诊断、默认字段、产物下载与越权/越界用例，**7 项通过**；`ruff check` 与 `ruff format --check` 通过。
- 浏览器实测（本地 API `QUANT_RESEARCH_AI_ENABLED=true`，临时造数后已清理）：
  - 菜单进入列表、项目详情、候选详情；状态与 API 一致，候选 #278 配置 diff/两张曲线/产物下载（HTTP 200）正常。
  - headless Chrome 在 390 / 820 / 1280 宽度逐页检查：页面 `scrollWidth == clientWidth` 无横向溢出；窄屏表格与标签栏内部滚动；Pad 宽度运行卡/报告两列、候选页两图并排。
