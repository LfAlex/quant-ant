# 26: 前端五页面（M3 验收）

**What to build:** 交付 React(Vite)+AntD+ECharts 前端五页面：/signals 选股榜单（TopN+因子贡献雷达+归因标签+事后胜率）、/factors 因子诊断（IC 曲线/分层/衰减/参数高原）、/backtest 回测报告（净值回撤+验证九条结论）、/strategy 策略配置台（表单式、JSON 双向同步、保存/克隆/版本）、/replay 复盘归因。M3 里程碑在此验收：配置台改参数→回测→保存→明日生效全走通；收盘后自动出"选了谁/为什么/事后对不对"。规格：详细设计 §10.2。

**Blocked by:** 25 FastAPI 全端点

**Status:** done

- [x] 五页面路由与导航可用（AntD Layout）
- [x] 榜单页含因子贡献雷达与事后胜率展示
- [x] 配置台表单 ↔ JSON 双向同步，保存后 API 校验通过
- [x] ECharts 图（雷达/IC 曲线/净值回撤）正常渲染
- [x] 开发期 Vite 代理 /api；生产由 FastAPI 托管
- [x] M3 验收演示走通：改参数→回测→保存→次日生效

## 执行备注

- 技术栈：React 18 + Vite 5 + AntD 5 + ECharts 5 + react-router-dom 6；`web/src/pages` 下五个页面，`EChart` 组件统一按需挂载/销毁实例。
- 生产托管：`quant/api/app.py` 用 `_SPAStaticFiles` 挂载 `web/dist`，非 API 的无扩展名路径回退 `index.html`（History 路由）；`/api/*` 缺失资源仍返回 JSON 404。开发期由 `vite.config.js` 代理 `/api`、`/healthz` 到 8000，实测 5173 代理返回 200。
- 配置台：`Form.useWatch` 表单 → JSON 实时同步，JSON 文本编辑反向回填表单；因子名用 AutoComplete（自由文本），权重和实时提示；保存/新建/克隆/激活走真实 API，配置非法时展示 422 错误列表。浏览器实测新建、保存、激活成功。
- 榜单页：选中行渲染因子贡献雷达；事后胜率按持有窗标签展示，命中率汇总表读取 `/api/signals/hit-tracking`。本机仅有 600519.SH 全历史日线，横截面榜单/因子库为空，因此用 Playwright 路由 mock（真实前端 + 生产构建）验证雷达与 IC 图渲染；空数据时展示明确的空态提示。
- 因子诊断：IC 统计卡、十分组柱状图、IC 衰减曲线、滚动 IC 双窗口折线、参数高原与复核日期表。
- 回测页：提交表单（区间/调仓/成交价/费用/滑点/容量/初始资金）→ 202 后台执行 → 2.5s 轮询 → 自动载入报告；净值与前端计算回撤双图、指标卡、验证九条面板（无报告时明确提示）、成交明细。
- 性能修复：`DefaultBackend._daily_index()` 一次建立 symbol→年分区索引，替代逐票 glob；全市场 5275 只标的 bars 加载从约 200s 降到 0.33s，且 `backtest_inputs` 复用同一份 bars 构造 meta。
- 稳健性：服务重启时 `PgRepository.recover_interrupted_backtests()` 把遗留 `running` 回测标记为失败，避免 UI 永久轮询。
- 演示数据（本地 `data/`，不入库不入 git）：`momentum_20` 因子值、`000300.SH` 指数日线；策略「M3演示策略」（id=2）在 2024-02-01~2024-06-30 实跑成功，run 4 = -9.01%、最大回撤 -16.63%，结果见 `data/backtests/run_4.json`。
- 测试：`tests/test_ticket26.py` 5 项（SPA 回退、API/缺失资源不误回退、启动恢复中断回测、诊断参数高原加载、报告 validation 字段）；全量 pytest 394 passed。
- 构建提示：`echarts`/`antd` vendor chunk 超过 500kB 属正常体积提示；已按 react/antd/echarts 手动分包。最终浏览器巡检五页无 console error。
