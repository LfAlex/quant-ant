# 121: 研究 Agent 循环与模型接入（阶段 2）

**What to build:** 在无模型闭环跑通后接入真实模型：复用现有 `quant/llm/client.py`（OpenAI 兼容、tools、json_mode、Token 计量），组装四段式 prompt、裁剪上下文、记录 `model_usage`，解析动作并交给编排器；阶段 2 不开放发布。

**Blocked by:** 105, 107, 109, 111

**Status:** deferred（阶段 2 / M4；无模型闭环验收通过后开启）
**Triage:** deferred

## 背景

- 决策：使用现有 ChatClient，不引入 Node/pi-ai（无 Python 绑定，跨进程桥收益不足）。
- 现有能力：`ChatResult` 含 prompt/completion tokens、tool_calls、finish_reason、latency；`quant/agent/` 有只读工具循环可参考，但研究动作必须走票 105 的信封与白名单。
- 预算见票 107；模型不是审批人，不持有数据库或券商凭证。

## 改动点

1. `research_ai/prompt.py`：四段式 prompt、上下文裁剪、`prompt_hash`；响应字节/深度限制。
2. `research_ai/llm.py`：调用 ChatClient，超时/重试/错误映射；测试注入 fake provider。
3. 循环：生成动作 → 票 105 解析校验 → 票 107 编排 → 诊断回填上下文；达到轮次/预算/收敛即停。
4. `model_usage` 记录模型、Token、缓存、费用、延迟、重试。
5. 阶段 2 只允许 `propose_factor`、`adjust_weights`、`patch_config`（按上线文档），`publish` 一律 403。
6. 总开关与模型开关分离，默认关闭。

## 验收

- [ ] fake provider 可跑完整回合，不产生真实费用
- [ ] 非法/截断/未知动作被拒并反馈给模型，循环可继续或停止
- [ ] `model_usage` 完整，费用口径可审计
- [ ] 预算触顶按票 107 分级停止
- [ ] 阶段 2 发布接口 403，模型无法自行发布
- [ ] 提示词与响应日志脱敏
- [ ] 相关测试与 `ruff check` 通过

## 延后说明

- 因子类动作在阶段 2 逐步开启；发布与级联仍走人工路径，不在本票范围。
