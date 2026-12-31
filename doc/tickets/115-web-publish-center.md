# 115: 前端发布中心（试发布 / 审批 / 回滚）

**What to build:** 新增发布中心页面：试发布 diff 预览、阻断项、审批单、发布与回滚记录；发布按钮二次确认并强制填写审批说明，未通过预览不可发布。

**Blocked by:** 112, 114

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计 6 发布中心与交互约束：

- 试发布必须先跑通才允许点“执行发布”；
- `blocking` 非空时按钮置灰并展示原因；
- 发布按钮对未审批用户禁用而不是隐藏（单人降级模式下为二次确认 + 理由）；
- 记录展示 `approval_mode`。

## 改动点

1. 页面：项目/候选选择 → 试发布 → diff 表（路径、旧值、新值）→ blocking/warnings → 审批单 → 发布/回滚。
2. 审批弹窗：二次确认 + 必填理由；单人模式显示“已降级”提示。
3. 发布记录表：版本、前后 hash、发布人、审批人（或降级标记）、`effective_from`、回滚关系。
4. 回滚操作二次确认。
5. 手机/Pad 适配：diff 表按字段折叠。

## 验收

- [x] 预览未通过时发布按钮置灰并显示阻断原因
- [x] 发布必须填写理由，记录显示降级标记
- [x] 回滚后可看到新版本与旧版本关系
- [x] 权限不足时按钮禁用而非隐藏
- [x] 窄屏无溢出
- [x] vitest + 浏览器实测通过

## 验收记录（2026-12-12）

- 页面与接入：
  - `web/src/pages/LabPublishPage.jsx`：项目/候选/模式选择 → 试发布 → 概要（策略、模式、重基/幂等重放、active 版本、三个 hash、diff 数）→ 阻断/警告 → 字段级 diff → 审批单 → 发布；下方发布记录表与回滚入口。
  - 发布按钮始终渲染，按 `preview` 是否通过、`blocking` 是否为空、审批单是否存在三态禁用并给出 Tooltip；发布用 Popconfirm 二次确认。
  - 审批弹窗强制填写审批说明并勾选确认；单人环境显示“降级单人”提示，`approval_by` 缺省为当前用户，服务端记录 `approval_mode=degraded_single`。
  - 回滚弹窗展示目标版本，强制理由与勾选；回滚生成新版本，记录表以 `v{from} → v{to}` 展示版本关系。
  - diff 在 `md` 及以上为四列表格，窄屏折叠为逐字段 Collapse（旧值/新值）。
  - `web/src/api.js` 增加 preview/approvals/publish/rollback 四个端点；`web/src/labShared.js` 增加发布/审批模式、短 hash 映射。
  - `web/src/App.jsx` 增加 `/lab/publish` 路由与兜底菜单；`scripts/migrate_publish_menu_20261212.sql` 插入 `strategy.publish`（sort 27）并授权 `super_admin`/`default`，已应用到本地库。
- 交互约束落地说明：当前系统没有独立审批人角色，本票不做基于不存在的角色隐藏按钮，而是按设计 6 的要求保持按钮可见、以“试发布通过 + 审批单存在”为启用条件；单人审批以二次确认 + 理由降级记录。
- 缺陷修复：回滚成功后 `resetPreview()` 会清空 `actionResult`，导致成功提示永不出现；已调整状态写入顺序，测试覆盖。
- 测试：
  - 新增 `LabPublishPage.test.jsx` 5 例：阻断时禁用审批/发布、审批必填与勾选后发布参数、记录审批模式/来源徽标与回滚参数、503 总开关提示、窄屏折叠 diff 展开旧值新值。
  - `App.navigation.test.jsx` 增加发布中心独立高亮断言；全量 `npx vitest run` **57 文件 / 419 项通过**，`npm run build` 通过。
- 浏览器实测（本地 API `QUANT_RESEARCH_AI_ENABLED=true`，临时造数后已清理）：
  - 造数：临时用户、策略、研究项目 #301、快照 #254、scored 试验 #280 与结果产物。
  - 选择项目/候选 → 试发布 `200`（无阻断）→ 生成审批单 `201`（#29，降级单人）→ 发布 `200`（v1→v2，记录含审批人、理由、模式与生效日）→ 回滚 `200`（v2→v3，模式“回滚”，hash 反向）。
  - 将试验临时置为 failed 后再次试发布：出现“阻断项（1）`TRIAL_NOT_SCORED`”，审批与发布按钮均置灰；随后恢复数据。
  - headless Chrome 在 1320 / 820 / 390 宽度检查：`scrollWidth == clientWidth` 无页面溢出；≥768 为 diff 表格，390 宽折叠为单字段面板且展开后旧值/新值正确。
