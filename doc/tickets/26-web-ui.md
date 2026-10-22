# 26: 前端五页面（M3 验收）

**What to build:** 交付 React(Vite)+AntD+ECharts 前端五页面：/signals 选股榜单（TopN+因子贡献雷达+归因标签+事后胜率）、/factors 因子诊断（IC 曲线/分层/衰减/参数高原）、/backtest 回测报告（净值回撤+验证九条结论）、/strategy 策略配置台（表单式、JSON 双向同步、保存/克隆/版本）、/replay 复盘归因。M3 里程碑在此验收：配置台改参数→回测→保存→明日生效全走通；收盘后自动出"选了谁/为什么/事后对不对"。规格：详细设计 §10.2。

**Blocked by:** 25 FastAPI 全端点

**Status:** ready-for-agent

- [ ] 五页面路由与导航可用（AntD Layout）
- [ ] 榜单页含因子贡献雷达与事后胜率展示
- [ ] 配置台表单 ↔ JSON 双向同步，保存后 API 校验通过
- [ ] ECharts 图（雷达/IC 曲线/净值回撤）正常渲染
- [ ] 开发期 Vite 代理 /api；生产由 FastAPI 托管
- [ ] M3 验收演示走通：改参数→回测→保存→次日生效
