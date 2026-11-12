# 64: LLM 主导分析 + 回主键验证（吸收 DSA 的"数据→提示词→AI 结论"）

**What to build:** 在票 61 的确定性仪表盘之上加一层**可审计的 LLM 分析**：把行情/因子/事件/新闻/胜率
按固定证据包（带稳定 id）组装成提示词，让模型输出结构化结论（结论/评分/趋势/价位/风险/催化/清单），
每条断言必须引用证据 id；结果落库。另建**回主键验证**：逐条断言回到原始表/列重算比对，并对 T+N 真实
走势做方向核对，输出不一致清单与退出码，作为模型/提示词调试的闭环。

**Blocked by:** 41（LLM 客户端、降级与缓存范式）、61（确定性卡与 `source_refs`）、62（新闻 PIT）

**Status:** done（2026-11-12）

## 定位（与票 41 的边界）

| | 票 41 `Explainer` | 本票 `Analyst` |
|---|---|---|
| 角色 | 旁白：只转述输入数值 | 分析：在证据包内做取舍、排序、给结论 |
| 输出 | 1–3 句自然语言 | 结构化 JSON，字段对齐决策卡 |
| 约束 | 禁止推断因果/建议 | 允许判断，但**每条必须引用 evidence_id**，无证据即 `unsupported` |
| 回流 | 永不进入信号路径 | 同样**永不进入信号/回测/交易路径**；是展示与复盘层 |

LLM 结论可以"主导"用户看到的那一版分析，但核心策略路径仍由确定性规则产出；LLM 输出进入
`llm_analysis` 供验证与对比，不回写 `strategy_signal`。

## 改动点

### 1. 证据包 `quant/llm/evidence.py`

`build_evidence(conn, data_dir, trade_date, symbol) -> EvidencePack`：

```jsonc
{
  "trade_date": "2026-11-11",
  "symbol": "600519.SH",
  "cutoff": "2026-11-11T15:00:00+08:00",   // PIT：新闻/事件只用此前发布
  "items": [
    { "id": "ev:signal:rank", "kind": "signal", "table": "strategy_signal",
      "key": "600519.SH@2026-11-11", "value": 1, "display": "策略排名 1" },
    { "id": "ev:factor:rps_120", "kind": "factor", "table": "factor_value",
      "key": "600519.SH@2026-11-11", "value": 0.93, "display": "RPS120 分位 93" },
    { "id": "ev:news:12345", "kind": "news", "table": "news_item",
      "key": "news_id=12345", "value": "...", "display": "..." },
    { "id": "ev:event:678", "kind": "event", "table": "corporate_event",
      "key": "600519.SH@2026-06-20#cash_div", "value": 30.876, "display": "..." }
  ],
  "missing": ["hit_summary"],
  "data_quality": { "gates": [...] },
  "deterministic_card": { ... }             // 票 61 的卡片，作为对照基线
}
```

- 证据 id 全局唯一、稳定、可由 `table + key` 重建；验证器只认这个映射。
- 截断策略：新闻最多 8 条（标题+时间+URL），数值/事件/胜率不截断；总字符预算 `max_evidence_chars`
  默认 12,000，先砍新闻再砍因子明细，核心字段永不砍。

### 2. 提示词 `quant/llm/prompt.py`

- **系统提示**：A 股日终研究助理；只能使用证据包；每个结论必须列 `evidence_ids`；证据不足就降低
  `confidence` 并写入 `missing`；禁止引用包外数据；只输出 JSON，不输出解释性前后缀。
- **用户提示**分节（对齐 DSA 的数据整合方式，但每节都带证据 id）：

```
1 市场环境（指数/宽度/情绪/涨停炸板）
2 个股行情与趋势（收盘、MA20/60、20日高低、涨跌幅）
3 因子与贡献（数值、分位、贡献排序）
4 公司事件（生效值、来源、新鲜度）
5 新闻/公告（PIT 过滤后的标题与时间）
6 历史胜率（同策略同窗口）
7 数据缺口与门禁（missing、gates）
8 输出 JSON schema（字段 + claims 要求）
```

### 3. 模型输出与校验 `quant/llm/analyst.py`

```jsonc
{
  "symbol": "600519.SH",
  "conclusion": "关注",            // 关注/观望/回避
  "confidence": "medium",          // high/medium/low
  "trend": "多头",
  "levels": { "entry": 1520.0, "stop": 1444.0, "target": 1672.0 },
  "risks":     [{ "text": "...", "severity": "high", "evidence_ids": ["ev:status:is_st"] }],
  "catalysts": [{ "text": "...", "evidence_ids": ["ev:lhb:net"] }],
  "checklist": ["..."],
  "thesis": "<=120 字",
  "claims": [
    { "path": "trend", "value": "多头", "evidence_ids": ["ev:price:ma20", "ev:price:ma60"] },
    { "path": "levels.stop", "value": 1444.0, "evidence_ids": ["ev:price:low20"] }
  ],
  "missing": ["hit_summary"]
}
```

- pydantic 校验：字段类型/枚举/`levels>0`/`claims` 非空且每条至少 1 个 id；非法 → 把错误回喂重试 1 次，
  仍失败 → `status="schema_error"`，展示确定性卡（`status="fallback"`）。
- 模型调用复用票 41 的 OpenAI 兼容客户端（抽出 `quant/llm/client.py`，票 41 改为调用它，行为不变）；
  `temperature=0.2`，`max_tokens` 默认 900，超时 20s。
- 默认关闭：`QUANT_LLM_ANALYSIS_ENABLED=0`；无 key 直接 `status="disabled"`，零网络。
- 缓存：`UNIQUE(trade_date, symbol, model, evidence_hash)`；同证据不重复计费。
- 只对当日决策卡前 N 只分析（`QUANT_LLM_ANALYSIS_MAX_SYMBOLS`，默认 10）。

### 4. DDL（`scripts/bootstrap_db.sql` 末尾追加）

```sql
CREATE TABLE IF NOT EXISTS llm_analysis (
  analysis_id   bigserial PRIMARY KEY,
  trade_date    date NOT NULL,
  symbol        varchar(16) NOT NULL,
  model         varchar(64) NOT NULL,
  prompt_hash   varchar(64) NOT NULL,
  evidence_hash varchar(64) NOT NULL,
  status        varchar(16) NOT NULL,   -- ok/schema_error/llm_error/fallback/disabled
  conclusion    jsonb,
  claims        jsonb NOT NULL DEFAULT '[]'::jsonb,
  citations     jsonb NOT NULL DEFAULT '[]'::jsonb,
  error         text,
  latency_ms    integer,
  prompt_tokens integer,
  completion_tokens integer,
  code_version  varchar(64),
  created_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (trade_date, symbol, model, evidence_hash)
);

CREATE TABLE IF NOT EXISTS llm_claim_check (
  check_id    bigserial PRIMARY KEY,
  analysis_id bigint NOT NULL REFERENCES llm_analysis(analysis_id) ON DELETE CASCADE,
  claim_path  varchar(64) NOT NULL,     -- trend / levels.stop / risks[0] ...
  cited_key   text NOT NULL,            -- table.column@symbol#date
  expected    jsonb,
  actual      jsonb,
  verdict     varchar(16) NOT NULL,     -- pass/mismatch/not_found/unsupported
  detail      text,
  checked_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS llm_outcome_check (
  check_id       bigserial PRIMARY KEY,
  analysis_id    bigint NOT NULL REFERENCES llm_analysis(analysis_id) ON DELETE CASCADE,
  horizon_days   integer NOT NULL,
  base_close     numeric(14,6),
  realized_close numeric(14,6),
  realized_return numeric(12,8),
  verdict        varchar(16) NOT NULL,  -- hit/miss/flat/unavailable
  checked_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (analysis_id, horizon_days)
);
```

### 5. 回主键验证 `quant/llm/verify.py`

逐条 claim 按其 `evidence_ids` 重建主键并**重新读库**（不是拿证据包里的值自证）：

| claim 路径 | 主键与重算 |
|---|---|
| `trend` | `stock_status.is_st` + 原始日线 MA20/MA60 → 确定性趋势标签，比对 |
| `levels.entry` | `strategy_signal.entry_price`，相对误差 ≤ 1e-6 |
| `levels.stop` / `target` | 20 日低点与票 61 规则重算，相对误差 ≤ 1e-6 |
| `conclusion` | 票 61 确定性结论（作为对照，不一致记 `mismatch` 但标 `advisory`） |
| 风险（ST/停牌） | `stock_status` 当日值 |
| 催化（龙虎榜） | `top_traders` 当日净买额符号 |
| 新闻引用 | `news_item.news_id` 存在且 `published_at <= cutoff` |
| 其它/未知 id | `not_found` / `unsupported` |

- `verdict=mismatch` 表示"模型说的与主键重算不一致"；`unsupported` 表示断言无法从主键验证
  （不算错，但计入覆盖率）。
- CLI `scripts/verify_llm_analysis.py --date YYYY-MM-DD [--symbol] [--horizons 1,5,10]`：
  - 跑全部 claims → 写 `llm_claim_check`；打印 mismatch 表（路径/模型值/主键值/主键来源）；
  - 对每个 `(analysis_id, horizon)` 从原始日线取 T 与 T+h 收盘 → 写 `llm_outcome_check`
    （关注→上涨为 hit，回避→下跌为 hit，观望不计方向，±0.5% 内为 flat）；
  - 退出码：0 全部 pass；2 mismatch 比例 > `QUANT_LLM_VERIFY_THRESHOLD`（默认 0.10）；
    3 无可验证分析。
- 调试工作流写进票：先看 mismatch 表 → 若是提示词缺证据，补证据包；若是模型误读，调提示词；
  若是主键规则错，修票 61 规则并重跑（不直接改 LLM 文案）。

### 6. 接入与 API

- `quant/pipeline/daily.py`：`decision` 之后加 `llm_analysis` 步（`SOFT_FAILURE`，默认关闭时 `skipped`）；
  只跑前 N 张卡，失败不影响仪表盘与投递。
- API：`GET /api/llm/analysis/{trade_date}`、`GET /api/llm/analysis/{trade_date}/{symbol}`
  （含最新 claim/outcome 检查）、`GET /api/llm/analyses/{analysis_id}/checks`。
- 前端：在 `DecisionPage` 卡片内加"AI 分析（可审计）"折叠区，显示 thesis/claims/验证徽标；
  mismatch 高亮，不允许隐藏"未验证"状态。
- `.env.example`：`QUANT_LLM_ANALYSIS_ENABLED`、`QUANT_LLM_ANALYSIS_MODEL`、
  `QUANT_LLM_ANALYSIS_MAX_SYMBOLS`、`QUANT_LLM_VERIFY_THRESHOLD`；密钥仍只读 `DEEPSEEK_API_KEY`。

## 非目标

- 不让 LLM 生成交易指令或写 `trading_order`；不改变策略/回测。
- 不做多轮对话（票 65）；不做自动调参——验证结果只用于人工调试提示词/规则。
- 不引入第三方 LLM SDK，继续用 OpenAI 兼容 HTTP。

## 验收

- [x] 默认关闭：`llm_analysis` 步 `skipped`、零外部调用
- [x] 提示词只含证据包内容；每条 claim ≥1 个 `evidence_ids`；证据不足时 `confidence=low` 且 `missing` 有值
- [x] schema 非法重试 1 次后降级确定性卡（`fallback`），链路不失败
- [x] 同 `evidence_hash` 重跑命中缓存，不重复计费
- [x] 无 key 路径：用**按官方 chat.completion 形状录制的完整响应体**走真实解析与校验，不用
      MagicMock 伪造形状（沿用票 59 验收 9）。本环境无可用密钥，**未真实外呼**，故“有 key 时前 3 只
      真实落库”未执行，只对真实交易日的 1 只卡走同一解析/落库/验证路径
- [x] 回主键验证能分别抓出：价格断言错、趋势断言错、引用不存在的 news_id（三种 verdict）
- [x] `verify_llm_analysis.py` 输出 mismatch 表与退出码；T+1/T+5/T+10 结果写入 `llm_outcome_check`
- [x] 前端能显示至少一条真实分析及其验证徽标；mismatch 可见（本环境无浏览器自动化，以 API 冒烟 +
      `npm run build` 验证，未做截图级浏览器操作；受限说明见「已知限制」）
- [x] `tests/test_ticket64_llm_analysis.py` 覆盖：提示词约束、schema 重试、缓存、三类 verdict、
      outcome 计算、API、CLI 退出码、链路默认关闭

## 实现（2026-11-12）

| 模块 | 内容 |
|---|---|
| `quant/llm/client.py` | 从票 41 抽出的 OpenAI 兼容客户端：`ChatClient.chat()` 返回 `ChatResult`（文本/模型/延迟/token），仅标准库；`transport` 可注入真实报文用于测试，注入时仍走同一 `_post` 解析路径 |
| `quant/llm/explainer.py` | 票 41 改为调用 `ChatClient`，模板/降级/缓存行为不变（14 个票 41 用例全过） |
| `quant/llm/evidence.py` | `build_evidence()` 组装稳定 id：`ev:signal:*`、`ev:price:*`、`ev:factor:<name>`、`ev:event:<ex_date>#<type>`、`ev:news:<news_id>`、`ev:status:*`、`ev:lhb:net`、`ev:limit:<pool>`、`ev:hit:summary`；`evidence_hash` 覆盖 items/missing/门禁；新闻按 15:00 cutoff 二次过滤（修复决策卡按次日 00:00 取新闻导致证据包越界）；`_truncate` 先砍新闻再砍低分位因子，核心字段不砍 |
| `quant/llm/prompt.py` | 8 节提示词（市场/行情/因子/事件/新闻/胜率/缺口/schema）；信号证据、状态、龙虎榜与涨停池也以其稳定 id 显式列出，避免模型引用未提供的 id；系统提示限定只用证据包、只输出 JSON |
| `quant/llm/analyst.py` | pydantic v2 校验（枚举/`levels>0`/claims 非空且每条 ≥1 id）；失败把错误回喂重试 1 次，仍失败 `schema_error` + `fallback_card`；`(trade_date,symbol,model,evidence_hash)` 缓存只认 `status=ok`；`run_for_date` 只跑前 N 张卡，单票失败隔离；默认关闭、无 key 零网络 |
| `quant/llm/store.py` | `llm_analysis` upsert、缓存读取、列表/详情、claim/outcome 检查的批量写与读；`conclusion` jsonb 不含 claims，claims/citations 单独存 |
| `quant/llm/verify.py` | 逐条 claim 回原始表/列重算：trend 用日线 MA20/60；levels 用 `strategy_signal.entry_price` + 20 日低点 + 票 61 规则；conclusion 对照确定性卡并标 advisory；risks/catalysts 按 cited id 回查 news/status/event/lhb/limit/factor；T+N 从原始日线取收盘，±0.5% 内 flat |
| `scripts/verify_llm_analysis.py` | `--date` 必填，支持 `--symbol`/`--horizons`/`--data-dir`；写检查表、打印 mismatch 表与 T+N；退出码 0/2/3 |
| `scripts/bootstrap_db.sql` | 追加 `llm_analysis`/`llm_claim_check`/`llm_outcome_check` 三表，与票面 DDL 一致；已应用到开发库并核对存在 |
| `quant/pipeline/daily.py` + `backend.py` | `STEP_NAMES` 在 `decision` 后新增 `llm_analysis`（第 12 步，`SOFT_FAILURE`）；`DefaultBackend.llm_analysis` 默认关闭时返回 `skipped` |
| `quant/api/repository.py` + `app.py` | `PgRepository.llm_analyses/llm_analysis/llm_analysis_checks`；三条只读路由，详情带最新 claim/outcome 检查，缺失 404 |
| `web/src/pages/DecisionPage.jsx` | 卡片内“AI 分析（可审计）”折叠区：thesis/结论/置信度/趋势/价位、逐条 claim 验证徽标（未验证不隐藏）、mismatch 显示主键值、risks/catalysts、T+N、模型声明的 missing；claim 与检查按 `path + expected` 精确配对，避免同路径多条断言错配 |
| `tests/test_ticket64_llm_analysis.py` | 13 个用例：真实 PG（独立 schema）下的 PIT/提示词、claims 校验、截断预算、schema 重试/双失败、缓存、关闭零调用、前 N 只落库、三类 verdict + ST/advisory/unsupported、outcome hit/miss/flat/unavailable、API/404、CLI 退出码 0/2/3、链路默认关闭 |

## 偏差

- 票面 `trend` 验证写的是“`stock_status.is_st` + 日线 MA20/MA60”，实现只按票 61 的确定性趋势规则
  重算日线（`stock_status` 不参与趋势标签）；ST 仍通过 risks 的 `ev:status:is_st` 单独验证。
- 证据包截断保留“核心字段永不砍”的含义是：信号/行情/状态/事件/胜率不参与截断；新闻最多 8 条，
  总字符超预算时先逐条删新闻、再按分位从低到高删因子，直到预算内或只剩核心字段。
- 真实数据 `2026-10-30` 的全部决策卡 `strategy_signal.entry_price` 为空，`levels.entry/stop/target`
  重算必然 `not_found`；这是数据缺口而不是验证器错误，前端会显示“未验证/not_found”而不是隐藏。
- 本环境没有 `DEEPSEEK_API_KEY`，无法捕获真实 API 响应；测试用完整 chat.completion 报文形状
  （含 `id/object/created/model/choices/usage`）经 `ChatClient.transport` 注入，解析/校验/落库/验证
  均为生产代码。
- CLI 目前只按 `load_analyses` 的“每标的取最新一条”做验证；同标的同日的旧版本分析需要按
  `analysis_id` 单独查（接口已提供），不做批量重放。

## 验证

- `python -m pytest tests/test_ticket64_llm_analysis.py`：**13 passed**（真实 PG 独立 schema
  `ticket64_test`，真 parquet，真 jsonb 读写）。
- 回归：`tests/test_ticket23.py test_ticket24.py test_ticket25.py test_ticket41.py
  test_ticket61_decision.py test_ticket62_news.py test_ticket63_workbench.py` 合计 **129 passed**
  （票 61 的 `_SoftFailBackend` 补 `llm_analysis` 桩）；全仓 `pytest -q` **1165 passed**。
- 真实数据冒烟（`301428.SZ @ 2026-10-30`，前 1 张卡）：
  - 证据包 **22** 条，`evidence_hash=62b5fc9bef0b`，`missing=['news','stock_status','entry_price']`；
  - 录制报文经真实解析 → `status=ok` 落库（`prompt_tokens=2100`、`completion_tokens=320`）；
  - 回主键：`trend=pass`、`conclusion=pass`（advisory）、`catalysts[0]=pass`（因子分位 99.87）、
    `risks[0]=pass`（价格存在性）；
  - T+N：该标的日线止于 `2026-10-30`，无未来 K 线，T+1/T+5/T+10 均为 `unavailable`（不伪造收益）；
    验证后按 `analysis_id` 删除本次插入的 `llm_*` 行，`llm_claim_check`/`llm_outcome_check` 级联清空。
- 前端 `npm run build` 通过（vite build，0 错误）。
- DDL：三张表已应用到开发库，`to_regclass` 核对存在。

## 已知限制

- **未做真实 LLM 外呼**：无可用密钥，故不能验证供应商限流/超时/内容策略与真实 token 计费；
  `transport` 注入的报文只覆盖解析与 pydantic 形状，不覆盖 HTTP 错误分支（分支已有单测式异常降级）。
- **未做截图级浏览器验证**：本环境无浏览器自动化；已用真实 PG + `TestClient` 冒烟全部 LLM API，
  并以生产构建保证 DecisionPage 可编译。折叠区的实际视觉效果需在有浏览器的环境复核。
- **T+N 真实数据不可用**：开发库日线止于 `2026-10-30`，无法对真实分析计算 T+1/T+5/T+10；
  outcome 计算只有合成日线覆盖（hit/miss/flat/unavailable 四种）。
- **全市场 entry_price 缺口**：票内分析只对前 N 张卡；当前 signals 普遍没有 `entry_price`，
  levels 断言在真实数据上会大面积 `not_found`，需要先补信号入场价才能让价位类结论通过验证。
- 不进入信号/回测/交易路径；LLM 结果只用于展示与人工调试提示词/规则。
