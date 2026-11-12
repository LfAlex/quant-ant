# 65: Agent 策略问股（W4 第二步：只读工具 + 预算护栏）

**What to build:** 一个默认关闭的多轮问股助手：模型通过**只读工具**查询信号、决策卡、因子、新闻、胜率、
市场概览后回答用户问题；会话与每次工具调用留痕；有工具调用次数/token/超时预算，超限即停并返回已得结论。
它不写库、不下单、不触发链路。

**Blocked by:** 64（`quant/llm/client.py` 与证据/引用范式）、63（工作台与运行监控）、61、62

**Status:** done（2026-11-12）

## 定位

- 与票 64 的区别：64 是"日终批处理，产出可审计结论"；本票是"用户追问，按需取数"。
- 与交易路径隔离：工具只读，禁止出现任何 `INSERT/UPDATE/DELETE` 与网关调用。

## 改动点

### 1. 新包 `quant/agent/`

| 模块 | 内容 |
|---|---|
| `tools.py` | 只读工具：`get_signals(date, strategy?)`、`get_decision_card(symbol, date)`、`get_factor(symbol, factor_id, date)`、`get_factor_history(symbol, factor_id, days)`、`get_news(symbol, days)`、`get_hit_stats(strategy_id, days)`、`get_market_overview(date)`、`get_llm_analysis(symbol, date)`；每个工具声明参数 schema、最大返回行数、耗时上限；返回统一 `{data, source_refs, truncated}` |
| `session.py` | `AgentSession` / `AgentTurn` 数据类；`AgentSessionStore` Protocol + `PgAgentSessionStore`（`agent_session` / `agent_turn`）；会话最多 20 轮 |
| `loop.py` | 工具调用循环：模型请求 → 解析 tool calls → 执行（白名单）→ 回填 → 直到无 tool call 或触预算；预算：最多 6 次工具调用、单次 20s、总 `max_tokens` 2,000；超限返回 `budget_exceeded` 与已完成部分 |
| `prompt.py` | 系统提示：只读、不得编造、引用 `source_refs`、不做投资建议免责声明、无数据就直说；禁止调用白名单之外的工具 |

### 2. 配置

`QUANT_AGENT_ENABLED=0`（默认关）、`QUANT_AGENT_MODEL`、`QUANT_AGENT_MAX_TOOL_CALLS=6`、
`QUANT_AGENT_TIMEOUT=20`、`QUANT_AGENT_MAX_TOKENS=2000`；复用 `DEEPSEEK_API_KEY` 与
`QUANT_LLM_*` base URL。关闭时 API 返回 503 `agent_disabled`，零外部调用。

### 3. DDL（`scripts/bootstrap_db.sql` 末尾追加）

```sql
CREATE TABLE IF NOT EXISTS agent_session (
  session_id  uuid PRIMARY KEY,
  title       varchar(120),
  model       varchar(64) NOT NULL,
  status      varchar(16) NOT NULL DEFAULT 'open',  -- open/closed
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS agent_turn (
  turn_id     bigserial PRIMARY KEY,
  session_id  uuid NOT NULL REFERENCES agent_session(session_id) ON DELETE CASCADE,
  role        varchar(12) NOT NULL,     -- user/assistant/tool
  content     text,
  tool_name   varchar(48),
  tool_args   jsonb,
  tool_result jsonb,
  source_refs jsonb NOT NULL DEFAULT '[]'::jsonb,
  latency_ms  integer,
  tokens      integer,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_agent_turn_session ON agent_turn (session_id, turn_id);
```

### 4. API 与前端

- `POST /api/agent/chat` `{session_id?, message}` → `{session_id, reply, citations, turns, budget}`；
  新会话自动创建；超预算时 `reply` 说明已停止并给出已有证据。
- `GET /api/agent/sessions?limit=20`、`GET /api/agent/sessions/{session_id}`（完整 turns）。
- `DELETE /api/agent/sessions/{session_id}`：仅标记 `closed`，不物理删除（留痕）。
- `web/src/pages/AgentPage.jsx` + `/agent` 路由：会话列表、消息流、引用来源折叠、预算用量；
  关闭时页面显示"未启用"说明。

### 5. 测试 `tests/test_ticket65_agent.py`

- 关闭时 503、零网络。
- 工具白名单：模型请求白名单外工具 → 拒绝并记录，不执行 SQL。
- 预算：工具调用/轮数/token 超限停止，返回部分结果。
- 取数正确性：工具结果与直接查库一致（真实表形状）。
- 会话落库与回读；`closed` 后不可再追问。
- LLM 响应使用录制体；不使用 MagicMock 伪造响应形状（沿用票 59 验收 9）。

## 非目标

- 不做写操作、不下单、不触发流水线、不改策略。
- 不做 RAG/向量库；工具直查主键。
- 不做多 Agent 编排。

## 验收

- [x] 默认关闭，API 503，零外部调用
- [x] 三类问题（"昨天策略选了什么/这只票为什么入选/最近新闻"）能经工具取数并带 `source_refs` 回答
- [x] 白名单外工具请求被拒绝且留痕；无任何写 SQL 路径
- [x] 预算超限停止并给出部分结果；单次请求最长不超过配置超时
- [x] 会话/轮次可回读；`closed` 会话拒绝新消息
- [x] 前端 `/agent` 可用；关闭态有明确说明

## 实现（2026-11-12）

### 包与模块

| 路径 | 内容 |
|---|---|
| `quant/agent/tools.py` | 8 个只读工具 + JSON schema + `openai_tools()` + `run_tool()`；每个工具声明 `max_rows`（默认 40）与 `timeout_s`（默认 5s），返回统一 `{data, source_refs, truncated}` |
| `quant/agent/session.py` | `AgentSession` / `AgentTurn` / `AgentSessionStore` Protocol / `PgAgentSessionStore`；追加式留痕，关闭只改 status；非法 uuid 直接按不存在处理 |
| `quant/agent/loop.py` | `AgentSettings`（环境变量）、`Agent.chat` 工具循环、预算护栏、白名单拒绝、轮数上限、`llm_error` 留痕 |
| `quant/agent/prompt.py` | 系统提示：只读、引用 source_refs、无数据直说、不做投资建议、300 字内 |
| `quant/agent/__init__.py` | 对外导出 `Agent` 与异常 |

### 工具清单

`get_signals` / `get_decision_card` / `get_factor` / `get_factor_history` / `get_news` /
`get_hit_stats` / `get_market_overview` / `get_llm_analysis`。
`source_refs` 形如 `strategy_signal@2026-10-30`、`news_item#123`、`factor_value@rps_120@2026-10-30`、
`llm_analysis@2026-10-30#600000.SH`。

### 客户端扩展

`quant/llm/client.py` 新增 `ChatClient.complete(messages, tools=...)` 与
`ToolCall` / `ChatResult.tool_calls`；`chat()` 改为其单轮封装，票 41/64 行为不变。

### 预算护栏

- 工具调用：`QUANT_AGENT_MAX_TOOL_CALLS`（默认 6），达到后停止执行并返回已得结论；
- token：累计 `completion_tokens` 不超过 `QUANT_AGENT_MAX_TOKENS`（默认 2000），单次调用
  `min(800, 剩余)`；
- 时间：`QUANT_AGENT_TIMEOUT`（默认 20s）同时用于 HTTP 超时与循环总时长检查；
- 会话：用户消息最多 20 轮，超限直接拒绝且不调用模型。

### DDL / API / 前端

- `scripts/bootstrap_db.sql` 末尾新增 `agent_session` / `agent_turn` + 索引，已应用到开发库；
- `POST /api/agent/chat`、`GET /api/agent/sessions`、`GET /api/agent/sessions/{id}`、
  `DELETE /api/agent/sessions/{id}`；关闭时统一 503 `agent_disabled`；
- `web/src/pages/AgentPage.jsx` + `/agent` 导航：会话列表、消息流、工具调用折叠、来源标签、
  预算用量、关闭态说明；`api.js` 增加 `del`；
- `.env.example` 增加 `QUANT_AGENT_ENABLED=0` 等 5 个配置，密钥仍只读 `DEEPSEEK_API_KEY`。

## 偏差与取舍

- **工具超时是协作式的**：本地只读查询很快，`run_tool` 在返回后按 `timeout_s` 标记 `slow/truncated`；
  真正的硬中断只覆盖 HTTP 请求（socket 超时），不做线程级强杀。票面"耗时上限"按此落地。
- **token 预算按累计输出计**：`completion_tokens` 累加；`prompt_tokens` 只记录不计入预算。
- **工具行数上限统一 40 行**：`get_signals` / `get_news` 等超限截断并置 `truncated=true`；
  `get_decision_card` / `get_factor` / `get_llm_analysis` 天然单行。
- **`get_news` 的相对时间**：`days` 以 `until`（默认当前 Asia/Shanghai 时间）为终点回溯；
  传入 `until=YYYY-MM-DD` 时按当日 23:59:59 截止，便于复盘。
- **会话轮数口径**：`turn_count` 只统计 `role=user` 的轮次；工具轮与助手轮不计入 20 轮上限。
- **API 层不依赖 Repository**：`create_app` 新增可注入 `agent`；默认按 `data_dir` 构造，
  测试用独立 schema 的连接工厂注入。没有密钥/关闭时路由直接 503，不触碰数据库。

## 验证

- `tests/test_ticket65_agent.py`：9 passed（真 PG 独立 schema `ticket65_test`；录制完整
  `chat.completion` 报文经 `transport` 注入）：
  - 关闭态 503 + 零模型调用；
  - 白名单外工具拒绝并留痕、`citations` 为空；
  - 预算 2 次工具调用后停止（`budget_exceeded`），共 3 次模型调用；
  - 轮数上限不触发模型调用；
  - 工具结果与直接查库一致（信号/新闻/LLM 分析），因子值 + 历史 + 分位；
  - 工具模块源码无写 SQL 关键字；
  - 会话落库回读（user/tool/assistant 三轮、工具结果与来源）、closed 拒绝新消息；
  - API chat/sessions/detail/close/404，以及模型异常留痕。
- 定向回归：`test_ticket23/24/25/41/61/62/63/64` 共 142 passed。
- 全仓 `pytest -q`：**1174 passed**。
- 前端 `npm run build` 通过（`dist/assets/index-DLXpaCxT.js`）。
- 真实数据冒烟（2026-10-30，`strategy_signal` 270 行）：模型请求 `get_signals` →
  返回 40 行（截断）→ 引用 `strategy_signal@2026-10-30` → 会话 3 轮落库可回读，
  冒烟会话已删除，开发库 `agent_session` 恢复为 0 行。

## 已知限制

- 本机没有可用 DeepSeek 密钥，真实外网调用未跑；响应体是按官方 `chat.completion` 形状录制的完整
  报文，解析/循环/落库均为生产代码路径。
- 工具超时不做线程级中断（见偏差）；若未来引入慢查询，应改为连接级 statement_timeout。
- 未做浏览器自动化，`/agent` 仅经 API 冒烟 + 构建验证；折叠区、预算标签等交互未人工点击。
- `get_hit_stats` 依赖 `data/hit_tracking` Parquet；缺失时返回空列表而非报错。
