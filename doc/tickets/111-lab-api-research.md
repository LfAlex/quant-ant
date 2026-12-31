# 111: `/api/lab` 研究核心端点

**What to build:** 新建 `quant/api/routers/lab.py`（前缀 `/api/lab`），暴露项目、动作、候选、诊断、报告、用量与因子回填端点；权限沿用 owner 模型，总开关关闭时 503。

**Blocked by:** 102, 107

**Status:** done（2026-12-12）
**Triage:** done

## 背景

`/api/research` 已被研究档案占用（`quant/api/routers/research.py`）。设计 5 的端点表共 22 个，本票只做研究核心，发布/锁箱与级联端点分别在票 112、116。

## 改动点

1. `lab.py` 并挂到 `app.py`；统一错误信封与错误码。
2. 端点：
   - `POST/GET /campaigns`、`GET /campaigns/{id}`；
   - `POST /campaigns/{id}/start|pause|stop`；
   - `POST /campaigns/{id}/actions`；
   - `GET /trials`、`GET /trials/{id}`、`GET /trials/{id}/diagnostics`；
   - `GET /campaigns/{id}/report`；
   - `GET /usage`；
   - `POST/GET /factors/{name}/backfill`、`GET /factors/{name}/coverage`。
3. 权限：研究员 = 当前 owner（`owner_scope`），super 可跨；跨 owner 读基线返回 `BASELINE_FORBIDDEN`。
4. 开关：`RESEARCH_AI_ENABLED=False` 时全部 503。
5. DSR/PBO 响应带 `n_trial/n_eff/indeterminate`，不把 None 渲染成 0。

## 验收

- [x] 端点全部可用，权限与 owner 隔离正确
- [x] 总开关关闭返回 503，不产生副作用
- [x] 错误码与设计表一致，4xx/200+skipped 区分正确
- [x] 报告返回 `n_trial/n_eff` 与不可判定状态
- [x] 回填端点能发起并查询进度/覆盖率
- [x] API 测试通过，`ruff check` 通过

## 验收记录（2026-12-12）

- 新增 `tests/test_lab_api.py`（6 项，独立 schema `lab_api_test`，克隆 17 张相关表）：
  - 项目创建/列表/启动/暂停/停止：重复 start 不重复开代；draft 状态 pause 返回 409 `INVALID_TRANSITION`；stop 后项目 `awaiting_review`、代次 `stopped`。
  - owner 隔离：alice 的项目 bob 列表不可见、直读 403 `BASELINE_FORBIDDEN`；以他人策略做基线同样 403；super 可跨 owner 查看。
  - 动作链路：未启动项目提交动作 409 `CAMPAIGN_NOT_RUNNING`；未知动作 422；非法 payload 422 `INVALID_VALUE`；等价 patch 返回 200 + `skipped`/`NOOP_PATCH`；有效 patch 建 trial 且重复提交幂等（usage.trials 保持 1）；控制类动作只记 action 不建 trial。
  - 试用/诊断：`/trials` 列表与详情可用；`DATA_INSUFFICIENT` 类失败进入诊断聚类；未知 trial 404；未知 trial status 422。
  - 报告：代末重排后 `n_trial` 与候选 rank 一致；`n_eff=NULL` 时 `n_eff_indeterminate=true` 且 `determinate=false`；指标缺失的候选 `dsr=null`、`indeterminate=true`；指定不存在代次 404。
  - 回填：POST 建 queued 作业并落 `task_run`（`factor_backfill`），重复发起 409 `BACKFILL_RUNNING`；GET 按 job 查询进度与覆盖率；manifest 落一天后覆盖率 1/3；越界区间 422 `FACTOR_VALUE_INVALID`。
  - 开关：`QUANT_RESEARCH_AI_ENABLED=false` 时列表/创建/用量均 503 `RESEARCH_DISABLED`，且 `research_campaign`/`research_action` 零新增。
- 修复：`BACKFILL_NOT_FOUND` 补入 `_STATUS_BY_CODE`（404），此前会落到默认 422。
- 说明：测试通过注入 `X-Test-User` 中间件模拟登录身份（鉴权中间件本身由票 91 测试覆盖）；`get_settings` 为 `lru_cache`，夹具在改开关后显式 `cache_clear`。
- 回归：研究子系统 9 个测试文件 74 项通过；`ruff check` 与 `ruff format --check` 通过。
