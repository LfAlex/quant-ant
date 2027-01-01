# 90: 推送图片、多模型路由与导入补强

**What to build:** 三件体验升级一次到位：① 决策卡/日报 Markdown 转图片推送（图文卡片取代纯文本）；② LLM 多模型路由 + Ollama 本地兜底（离线可用，不绑单一 key）；③ 自选股导入支持 Excel / 剪贴板 / 截图识别。来源：daily_stock_analysis 二吸收（见 P9）。

**Blocked by:** 41（LLM 客户端）、60（通知平台）、66（自选股导入）

**Status:** in-progress
**Triage:** in-progress

离线 PNG 渲染成功，企微及钉钉回退通过模拟验证。真实收图和本机 Ollama 仍待验。 [验收记录](../local-validation-20261231.md)

## 改动点

1. **md→image**：复用已有 playwright 可选依赖渲染 Markdown 卡片为 PNG，经通知平台以图片消息投递（钉钉/企微）；未安装依赖时降级纯文本，不阻断链路。内容生产仍归票 61/64，本票只负责"把给定 Markdown 变成图片并投递"。
2. **多模型路由**：provider 抽象（deepseek / openai 兼容 / ollama），优先级与故障回退配置化；ollama 默认指向本机 11434 作为离线兜底；票 64 回主键验证对 provider 无感；默认行为不变（DeepSeek）。所有开关默认关闭的既有红线不动。
3. **导入补强**：xlsx 文件导入（列映射宽松、逐条归类沿用票 66 的 added/existing/unknown/ambiguous 语义）；剪贴板粘贴增强解析；**截图导入走多模态模型识别候选列表，人工确认后才入库**——识别失败只报不猜，绝不静默写入。

## 验收

- [ ] 图片推送：装 playwright 后钉钉收到图片消息；未配置收到文本且链路不失败
- [ ] 多模型：切换 provider 回退路径正确；ollama 离线完成一次解释；默认配置行为不变
- [ ] xlsx/截图导入测试：正常、乱格式、空表、识别失败四路
- [x] 截图识别结果必须经人工确认入库，无静默写入
- [ ] 全部功能缺依赖/未配置时降级不阻断
- [x] `ruff check` 通过
