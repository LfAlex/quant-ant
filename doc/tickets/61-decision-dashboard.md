# 61: 决策仪表盘（W1：确定性结论 + 可回溯证据 + 关键价位）

**What to build:** 新增 `quant/reporting/decision.py`，把库里已有的信号、因子、事件、状态、涨停池/龙虎榜、
事后胜率组装成一张**可直接看的决策仪表盘**：每只入选标的给出结论（关注/观望/回避）、评分与分位、趋势、
关键价位（入场/止损/目标）、风险、催化、操作检查清单，并且**每个字段都带 `source_refs` 指回表/列/日期**。
仪表盘完全由规则与库内数据决定，不调用 LLM；LLM 主导分析在票 64 另起一层，只消费本票的契约。

**Blocked by:** 23（日终链路）、57（榜单整集替换，避免幽灵行）、58/59（事件生效值与新鲜度）、33（血缘/新鲜度）

**Status:** done（2026-11-12）

## 背景与吸收来源

参考 `ZhuLinsen/daily_stock_analysis` 的"决策仪表盘"字段契约：

> 核心结论、评分、趋势、买卖点位、风险警报、催化因素、操作检查清单

我们已有的数据比它更硬（PIT、双源、事后胜率），缺的是**把散在各表里的东西按"一只票一张卡"组装**。
本票不新增数据源、不改信号生成、不改复权算法。

## 改动点

### 1. 数据来源（只读，全部为现有表/文件）

| 卡片字段 | 来源 |
|---|---|
| 入选与排名、权重、分数、因子贡献、确认规则 | `strategy_signal`（已过票 57 整集替换） |
| 名称/板块/上市日 | `stock` |
| 趋势与关键价位 | `quant.data.store.read_daily(data_dir, symbol)` 原始日线（不复权，与 `entry_price` 同口径） |
| 风险：ST/停牌 | `stock_status`（票 54 口径） |
| 风险：涨停/炸板 | `limit_pool`（当日） |
| 催化：龙虎榜净买/席位 | `top_traders`（当日/近 5 日） |
| 催化：概念/板块/机构 | 因子值（`sector`/`institution` 族） |
| 事件：分红送转/除权 | `corporate_event` + `corporate_event_source`（票 58 生效值） |
| 历史胜率 | `strategy_signal.hit_summary`（票 22 回填） |
| 市场氛围 | `quant.market_review.market_overview / limit_up_review / top_traders_review` |
| 数据质量门禁 | 票 58/59 事件新鲜度、票 51 因子新鲜度/厚度、票 57 榜单发布完整性 |

### 2. 输出契约（`build_decision(...) -> dict`）

```jsonc
{
  "trade_date": "2026-11-11",
  "generated_at": "2026-11-11T18:02:03+08:00",
  "market": { "overview": {...}, "limit_up": {...}, "top_traders": {...} },
  "strategies": [{ "strategy_id": 1, "name": "RPS 动量突破", "version": 3 }],
  "cards": [{
    "symbol": "600519.SH", "name": "贵州茅台", "board": "主板",
    "strategy_id": 1, "rank": 1, "weight": 0.08, "score": 1.25,
    "score_percentile": 96.4,
    "conclusion": "关注",              // 关注/观望/回避，规则见 §3
    "trend": "多头",                   // 多头/震荡/空头/未知
    "levels": {
      "entry": 1520.00, "stop": 1444.00, "target": 1672.00,
      "basis": "entry=signal.entry_price; stop=20日低点; target=entry+2R"
    },
    "risks":    [{ "code": "ST", "text": "...", "severity": "high",
                   "source_refs": ["stock_status:600519.SH@2026-11-11#is_st"] }],
    "catalysts":[{ "code": "LHB_NET_BUY", "text": "...",
                   "source_refs": ["top_traders:600519.SH@2026-11-11#net_amount"] }],
    "checklist": ["开盘不高于 entry×1.03", "跌破 stop 当日不补", "..."],
    "evidence": { "factor_percentiles": {...}, "events": [...], "hit_stats": {...} },
    "source_refs": ["strategy_signal:600519.SH@2026-11-11", "..."],
    "missing": ["news"]                // 缺什么就写什么，不填占位值
  }],
  "data_quality": {
    "gates": [{ "name": "event_freshness", "status": "pass|warn|fail", "detail": {...} }],
    "degraded_cards": []
  }
}
```

### 3. 确定性规则（写进代码常量，可单测）

- **结论**：`回避` 若任一高风险（ST/停牌/退市整理/事件门禁 fail 且落在该票）；否则 `关注` 若
  分数分位 ≥ 80 且无中风险；其余 `观望`。
- **趋势**：收盘价相对 MA20/MA60（原始价）判定；数据不足 → `未知`，不用因子值猜。
- **止损**：`min(20 日低点, entry × (1 - 5%))`；**目标**：`entry + 2 × (entry - stop)`。
  任一输入缺失 → 该字段 `null`，`basis` 写明缺什么。
- **风险/催化**：只输出有库内证据的条目；每条必须带 `source_refs`，不允许生成性文案。
- **`missing`**：按字段列出缺失输入（如无新闻、无 hit_summary），供前端灰显与票 64 的 LLM 提示词使用。

### 4. 落库与日终链路

- DDL（`scripts/bootstrap_db.sql` 末尾追加）：

```sql
CREATE TABLE IF NOT EXISTS decision_report (
  trade_date   date PRIMARY KEY,
  payload      jsonb NOT NULL,
  content_hash varchar(64) NOT NULL,
  code_version varchar(64),
  generated_at timestamptz NOT NULL DEFAULT now()
);
```

- `build_decision` 幂等：同 `trade_date` 重算 upsert 单行，`content_hash` 不变则 `generated_at` 不刷新。
- `quant/pipeline/daily.py`：`STEP_NAMES` 在 `hit_tracking` 与 `delivery` 之间插入 `decision`
  （加入 `SOFT_FAILURE`，失败不阻断投递）；`PipelineBackend` 增加对应方法。
- `quant/pipeline/backend.py`：实现 `decision(ctx)`，落库并把摘要放进 `ctx.details`；
  `delivery()` 改为把仪表盘渲染成文本，经票 60 的 `NotifyRouter(kind="report")` 发送。
- 无信号日：仍生成仪表盘（`cards=[]`），`market` 与 `data_quality` 照常，不报错。

### 5. API 与前端

- `GET /api/reports/decision/{trade_date}` → 仪表盘 JSON（无记录 404）。
- `GET /api/reports/decision/history?limit=30` → `[{trade_date, cards, degraded}]`。
- `web/src/pages/DecisionPage.jsx` + `/decision` 路由与导航：市场概览条、卡片列表（结论色块、评分、
  趋势、三档价位、风险/催化、清单）、数据质量提示；缺数据字段显示"未提供"。
- 前端只渲染接口字段，不在浏览器重算结论。

## 非目标

- 不接 LLM（票 64）；不接新闻（票 62，仪表盘对 `news` 只预留空字段）。
- 不改信号生成、因子口径、回测和撮合；不新增外部数据源。
- 不做 PDF（票 39 已有周报/月报）。

## 验收

- [x] 任选一个真实交易日生成仪表盘：卡片字段与 `strategy_signal`/日线/状态/涨停池逐项对得上，
      抽查 3 张卡的 `source_refs` 能在库里取回原值
- [x] 同一 `trade_date` 连跑两次：`decision_report` 仍 1 行、`content_hash` 相同
- [x] 停牌/ST 标的出现在信号里时结论为 `回避`，风险带 `stock_status` 引用
- [x] 事件新鲜度 fail 或因子门禁 warn 时：`data_quality.gates` 可见，受影响卡片列入 `degraded_cards`，
      仪表盘仍生成
- [x] 无信号日生成 `cards=[]` 的仪表盘，不抛异常
- [x] 日终链路 `decision` 步失败只降级不阻断；`delivery` 经票 60 路由发送（RecordingNotifier 断言内容）
- [x] `GET /api/reports/decision/*` 正常/404/history；浏览器真实数据渲染（截图或文字记录）
- [x] `tests/test_ticket61_decision.py`：规则/缺数据/幂等/门禁降级/API；jsonb 与日线形状用真实返回，
      不用 MagicMock 伪造（沿用票 59 验收 9）

## 实现（2026-11-12）

| 模块 | 内容 |
|---|---|
| `quant/reporting/decision.py` | `build_decision` / `save_decision` / `load_decision` / `decision_history` / `summarize_decision`；规则常量（结论/趋势/止损/目标/分位）集中为 `DecisionSettings` 默认值 |
| `quant/pipeline/daily.py` | `STEP_NAMES` 插入 `decision`（`hit_tracking` 与 `delivery` 之间），列入 `SOFT_FAILURE`；`_notify_success` 在 `ctx.details["report_sent"]` 时不再补发通用报告 |
| `quant/pipeline/backend.py` | `DefaultBackend.decision` 构建+落库+摘要；`delivery` 把仪表盘渲染成文本走 `NotifyRouter(kind="report")`，`dedupe_key=report:{trade_date}:{run_id}` |
| `quant/pipeline/freshness.py` | `check_events` 增加 `include_gap_scan` / `scope_conflicts`；`run_event_gate` 只保留三项卡人检查（缺口扫描要逐标的读 parquet，留在 CLI 信息项） |
| `quant/api/schemas.py` / `repository.py` / `app.py` | `GET /api/reports/decision/{trade_date}`、`GET /api/reports/decision/history`（路由先于通用 `/api/reports/{kind}`） |
| `web/src/pages/DecisionPage.jsx` | 市场概览条、按日期/历史下拉加载、卡片（结论色块/评分/趋势/三档价位/风险/催化/清单/证据/缺失输入）、门禁提示 |
| `scripts/bootstrap_db.sql` | `decision_report` DDL（`trade_date` 主键 + `payload` jsonb + `content_hash`） |

### 验证

- `tests/test_ticket61_decision.py` **10 项通过**（真 PG 隔离 schema + 真 parquet + 真 jsonb；覆盖规则/短历史/无信号日/门禁降级/幂等/API/投递/失败降级）。
- 全量测试 **1105 passed**；`ruff check` / `ruff format` 通过。
- 真实数据（2026-10-30，最新完整信号日）：**173 张卡 / 7 个策略**，门禁 `event_freshness`、`factors`、`signals` 全 pass，`degraded_cards=[]`。
  构建耗时 **71–86s**（其中 `market_overview` 全市场扫描约 70s 属既有成本；`_read_bars` 已改为只读当年+去年两个分区）。
- 独立验收购对（不复用模块内部读取函数）：173 张卡的 rank/评分/权重/分位/收盘/趋势/入场止损目标/结论全部与
  `strategy_signal`、全历史 parquet 重算一致；**784 条 `source_refs` 全部可解析**（表行/列/日期逐条回得去）；
  抽查 `301428.SZ`、`600289.SH`、`002164.SZ`：收盘价、涨停/炸板、龙虎榜净买与库内原值一致。
- 幂等：同日重跑 `changed=False`，`decision_report` 保持 1 行，`content_hash=d4b4786e…`、`generated_at` 不刷新。
- 浏览器（Vite + API，Playwright）：选历史 `2026-10-30（173 只 / 降级 0）`，首页显示市场氛围
  上涨 891 / 下跌 4,600 / 涨停 47 / 炸板 31 / 最高连板 5 / 情绪阶段 发酵；首卡 `301428.SZ 世纪恒通 关注 / 分位 100.0% / 收盘 40.99 /
  机构席位净买入 1950.28 万`，缺输入显示 `news / stock_status / entry_price`。

### 已知数据侧限制（不是本票逻辑问题）

- `stock_status` 2026-10 每日只有 **594 行**（票 08 的覆盖面），149/173 张卡缺状态行 → 只能写
  `missing: stock_status`，无法判 ST/停牌；补齐状态宽表后同一份规则即可生效。
- 信号日当天的 `strategy_signal.entry_price` 全部为空（票 22 在次日回填），因此**信号当日**的入场/止损/目标
  一律 `null` 且 `basis` 写明缺什么；按契约不拿收盘价顶替。回填后重跑 `decision` 步即可得到完整三档价位。
