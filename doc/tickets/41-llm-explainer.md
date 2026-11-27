# 41: LLM 解释（DeepSeek，可关）

**What to build:** `quant/llm/explainer.py`：输入结构化因子贡献/条件胜率/形态状态，输出 1–3 句中文解释；支持选股解释、回测摘要、市场解读。默认关闭；`DEEPSEEK_API_KEY` 缺失或调用失败时降级为模板文案。输出永不进入信号路径，所有文案标注"AI 生成，仅供参考"。

**Blocked by:** 36

**Status:** done

- [x] 开关关闭时零外部调用
- [x] 无 key/超时/限流均降级且不阻断页面
- [x] 提示词禁止编造因果，只允许转述输入数值
- [x] 输出落库或缓存，避免重复计费
- [x] 单测：mock LLM 返回 + 失败降级

**执行备注：** 仅调用 DeepSeek 兼容 OpenAI 的 chat completions；密钥只读环境变量。

## 实现

| 模块 | 内容 |
|---|---|
| `quant/llm/explainer.py` | `Explainer.explain(kind, payload)`；`selection` / `backtest` / `market` 三类模板；DeepSeek 调用；磁盘缓存 |
| `quant/llm/__init__.py` | 仅导出解释器，未被因子、策略、撮合或下单模块引用 |
| `quant/api/app.py` | `POST /api/explain`，失败只返回模板，不抛 5xx |
| `quant/api/schemas.py` | `ExplainRequest` / `ExplanationResponse` |
| `.env.example` | `QUANT_LLM_ENABLED`、`DEEPSEEK_API_KEY`、可选 base URL/model/timeout |

### 行为

- 开关：`QUANT_LLM_ENABLED=1` 才可能调用外部；默认 `0`，关闭时直接返回模板，零网络请求。
- 密钥：只读 `DEEPSEEK_API_KEY`（兼容 `QUANT_DEEPSEEK_API_KEY`），不落库、不写日志。
- 请求：OpenAI 兼容 `POST {base_url}/chat/completions`，`temperature=0.2`，`max_tokens=220`，超时默认 10 秒。
- 降级：关闭（`disabled`）、无 key（`no_api_key`）、HTTP/网络/超时（`llm_error:*`）、空响应（`empty_response`）均返回模板，`source=template`。
- 提示词：系统提示与用户提示都明确“只允许转述 JSON 数值/名称/标签，禁止推断因果、预测涨跌、给出买卖建议”。
- 缓存：成功文案按 `sha256(kind + payload + model)` 写入 `data/llm_cache/*.json`，重复请求 `cached=true` 且不再计费；写缓存失败只告警。
- 文案：统一附 `disclaimer="AI 生成，仅供参考"`；解释结果只经 API 返回，不进入 `Signal`、回测或交易路径。

## 验证

- `tests/test_ticket41.py` **14 项通过**：关闭零调用、无 key 降级、异常/空响应降级、提示词约束、缓存命中、三类模板、API 正常/非法 kind/openapi。
- `tests/test_ticket25.py` 35 项联合通过；ruff 通过。
- 真实数据（API 8012，默认关闭）：
  - 市场：`2026-10-30 上涨 119 家、下跌 207 家，上涨占比 36.50%。涨停 47 家，炸板 31 家，最高 5 板。情绪温度 63.90，阶段「发酵」，趋势「降温」。`
  - 选股：`2026-10-29 策略「RPS 动量突破」；第 1 名 601919.SH；综合得分 1.25；权重 8.00%；主要贡献因子：rps_120 +0.65、rps_breakout +0.60。`
  - 回测：使用票 40 A/B 真实指标，正确转述区间、收益、回撤、换手、成交笔数与成本。
- 限制：当前环境无 `DEEPSEEK_API_KEY`，真实模型调用未发生；调用成功路径由注入 mock client 的单测覆盖，接入密钥后无需改代码。
