# 任务票索引（M0–M3）

Tracer-bullet 任务票：每张是一个端到端可验证的垂直切片、定位为单个 AI 会话可完成。编号即依赖序——每票 Blocked by 引用的票号均小于自身编号。

- 模板与规则：`What to build`（行为而非实现）/ `Blocked by` / `Status` / 验收 checkbox / `Triage`（P7 起，由 to-spec 发布时打 `ready-for-agent`）
- 开工规则（frontier 法）：任何"阻塞票全部完成"的票即可开工；01 无阻塞，随时可开始
- 需求与规格来源：`../量化需求-v5.md`、`../量化系统技术方案详细设计.md`（各票内引用其章节号）

## M0 数据基建

| # | 票 | 阻塞于 |
|---|---|---|
| 01 | [工程骨架与工具链](01-project-skeleton.md) | — |
| 02 | [PG schema + 市场规则 + 交易日历](02-pg-schema-rules-calendar.md) | 01 |
| 03 | [Ingestion 骨架 + AkShare 原始日线](03-ingestion-akshare-daily.md) | 02 |
| 04 | [baostock 补源 + 双源切换 + 交叉校验](04-baostock-fallback-crosscheck.md) | 03 |
| 05 | [复权引擎（事件→qfq/hfq）](05-adjust-engine.md) | 04 |
| 06 | [QueryAdapter 统一读库](06-query-adapter.md) | 05 |
| 07 | [财务 PIT + 估值 + 申万行业](07-financials-pit-valuation-industry.md) | 06 |
| 08 | [另类与状态数据](08-alt-status-data.md) | 04 |
| 09 | [全量回溯 2007→今 + M0 验收](09-backfill-2007-m0-acceptance.md) | 07, 08 |

## M1 因子引擎

| # | 票 | 阻塞于 |
|---|---|---|
| 10 | [FactorEngine 抽象 + 函数式注册](10-factor-engine-registry.md) | 06 |
| 11 | [预处理流水线](11-preprocess-pipeline.md) | 07, 10 |
| 12 | [量价技术因子 ×5](12-tech-factors.md) | 11 |
| 13 | [基本面/资金/另类因子 ×7](13-fundamental-capital-alt-factors.md) | 08, 12 |
| 14 | [因子诊断（IC/分层/衰减/参数高原）](14-factor-diagnostics.md) | 09, 13 |
| 15 | [版本血缘 + 历史重放](15-lineage-replay.md) | 13 |

## M2 回测引擎

| # | 票 | 阻塞于 |
|---|---|---|
| 16 | [撮合器 + 账户 + 费用](16-matcher-account-fees.md) | 06 |
| 17 | [事件循环引擎 + 绩效](17-backtest-engine-perf.md) | 16 |
| 18 | [ConfigurableStrategy + 出厂 3 配置](18-configurable-strategy.md) | 13, 15 |
| 19 | [300 等权锚点回测（可信 gate）](19-anchor-300.md) | 09, 17 |
| 20 | [rqalpha 语义对照器](20-rqalpha-parity.md) | 17 |
| 21 | [验证九条 + 三配置报告（M2 验收）](21-validation-nine-m2.md) | 18, 19, 20 |

## M3 闭环 + UI

| # | 票 | 阻塞于 |
|---|---|---|
| 22 | [事后胜率追踪（U1）](22-hit-tracking.md) | 18 |
| 23 | [日终主链路 8 步编排（幂等）](23-daily-pipeline.md) | 21, 22 |
| 24 | [APScheduler 常驻调度](24-scheduler.md) | 23 |
| 25 | [FastAPI 全端点](25-fastapi.md) | 14, 23 |
| 26 | [前端五页面（M3 验收）](26-web-ui.md) | 25 |

## M4 真实数据闭环（用户要求，立即执行）

| # | 票 | 阻塞于 |
|---|---|---|
| 27 | [财务 PIT 真实抓取](27-real-financials-ingestion.md) | 07 |
| 28 | [估值与行业真实抓取](28-real-valuation-industry-ingestion.md) | 27 |
| 29 | [除权除息事件真实抓取](29-real-events-ingestion.md) | 27 |
| 30 | [资金流与另类数据接入流水线](30-alt-data-pipeline.md) | 27, 28, 29 |
| 31 | [因子注册 bootstrap](31-factor-bootstrap.md) | 30 |
| 32 | [指数成分快照 + M2 CLI](32-index-members-m2-cli.md) | 31 |
| 33 | [血缘/experiment_log/新鲜度](33-lineage-experiment-freshness.md) | 31 |

## P2 策略厚度 + 复盘成型

| # | 票 | 阻塞于 |
|---|---|---|
| 34 | [概念板块 + 龙头/机构抱团](34-concept-leader-institution.md) | 33 |
| 35 | [涨停情绪 + 技术形态](35-limit-emotion-technical-patterns.md) | 34 |
| 36 | [次日确认规则层](36-next-day-confirm.md) | 35 |
| 37 | [自动降权](37-auto-downweight.md) | 34 |
| 38 | [复盘模板 + 市场页](38-replay-templates-market-page.md) | 35 |
| 39 | [周报/月报 PDF](39-report-pdf.md) | 38 |
| 40 | [组合优化 A/B](40-portfolio-optimizer.md) | 34 |
| 41 | [LLM 解释](41-llm-explainer.md) | 36 |

## P3 模拟盘

| # | 票 | 阻塞于 |
|---|---|---|
| 42 | [TradeGateway + PaperGateway](42-trade-gateway-paper.md) | 41 |
| 43 | [OMS + PreTradeRisk](43-oms-pretrade-risk.md) | 42 |
| 44 | [TCA](44-tca.md) | 43 |

## P4 日内/实时

| # | 票 | 阻塞于 |
|---|---|---|
| 45 | [分钟线存储](45-minute-store.md) | 44 |
| 46 | [日内策略 + 盘中确认](46-intraday-confirm-executor.md) | 45 |
| 47 | [L2 回放](47-l2-replay.md) | 46 |

## P5 实盘

| # | 票 | 阻塞于 |
|---|---|---|
| 48 | [LiveGateway + 最小验证通道](48-live-gateway-min-validation.md) | 44 |
| 49 | [合规红线 + Kill Switch](49-compliance-killswitch-audit.md) | 48 |
| 50 | [报备材料 + P5 演练](50-p5-report-drill.md) | 49 |

## 数据质量补账（真实数据闭环之后）

| # | 票 | 阻塞于 |
|---|---|---|
| 51 | [因子历史厚度与当日宽度审计](51-factor-coverage-audit.md) | 31, 33 |
| 52 | [资产负债表落库 + 硬过滤整列缺失失败关闭](52-balance-sheet-ingestion-filter-failclosed.md) | 27, 18, 51 |
| 53 | [出厂配置阈值可满足性体检](53-config-threshold-feasibility.md) | 18, 31, 51 |
| 54 | [量价因子停牌日伪值（rolling min_periods）](54-phantom-factor-values-on-suspended-days.md) | 11, 12, 51 |
| 55 | [锚点相关性 0.9313 归因](55-anchor-correlation-attribution.md) | 19, 32, 51 |
| 56 | [换手率双源单位不一致污染派生流通市值](56-turnover-rate-unit-mismatch.md) | 03, 04, 53 |
| 57 | [榜单落库不可重入——重算后旧行不清](57-signal-publish-ghost-rows.md) | 18, 33, 56 |
| 58 | [除权除息事件双源合并与新鲜度门禁](58-corporate-event-dual-source-merge.md) | 05, 08, 29, 55 |
| 59 | [除权除息事件全市场回补 + 抓取尝试台账](59-market-wide-event-backfill.md) | 58, 05, 15, 54 |

## P6 吸收 daily_stock_analysis（用户要求：按 W2→W1→W3→W4 开发）

| # | 票 | 阻塞于 |
|---|---|---|
| 60 | [通知平台（W2：多通道路由 + 失败隔离 + 去重）](60-notify-platform.md) | 23 |
| 61 | [决策仪表盘（W1：确定性结论 + 可回溯证据 + 关键价位）](61-decision-dashboard.md) | 23, 57, 58, 59, 33 |
| 62 | [新闻/公告层（W3：多源抓取 + 去重 + PIT 新鲜度）](62-news-layer.md) | 23, 33, 58 |
| 63 | [工作台（W4 第一步：运行监控 + 代码补全 + 报告历史）](63-workbench.md) | 23, 24, 25, 26, 61 |
| 64 | [LLM 主导分析 + 回主键验证](64-llm-led-analysis-verification.md) | 41, 61, 62 |
| 65 | [Agent 策略问股（W4 第二步：只读工具 + 预算护栏）](65-agent-qa.md) | 64, 63, 61, 62 |
| 66 | [自选股与智能导入（W5：自选清单 + 批量补全 + 聚合卡片）](66-watchlist-smart-import.md) | 25, 26, 61, 62, 63, 64 |

## P7 社区舆情（淘股吧 / 同花顺）

设计来源：`../design/社区舆情采集设计.md`。两张平台只采公开列表层，不登录、不抓评论、不做情绪打分（票 72 才碰内容）。
编号即依赖序：67 基座 → 68/70 两站补维度 → 69 评分 → 71 展示 → 72 内容与因子。

| # | 票 | 阻塞于 |
|---|---|---|
| 67 | [社区采集基座（淘股吧 discover + Transport 契约 + 三表）](67-social-crawl-foundation.md) | 62, 33 |
| 68 | [作者维度与粉丝快照（榜单种子 + 粉丝数时序）](68-social-author-dimension.md) | 67 |
| 69 | [博主评分（三档降级 + 命中广度冷启动）](69-social-author-score.md) | 68 |
| 70 | [同花顺社区 Provider（浏览器后端 + cookie 预热 + 降级）](70-ths-provider.md) | 67 |
| 71 | [社区舆情 API + Web 页面](71-social-api-web.md) | 68, 69, 70 |
| 72 | [正文与观点抽取、一帖多股、舆情因子验证](72-social-content-factor.md) | 69, 71, 64 |

并行轨道（67 之后）：作者轨 68→69 ∥ 同花顺轨 70，在 71 汇合。

## P8 战法手册落地（A 股战法量化手册 v3.1）

设计来源：`../design/战法手册落地设计.md`。A 层 13 条战法日线可自动，B 层 4 条降级近似，C/C′ 不产生自动信号。

| # | 票 | 阻塞于 |
|---|---|---|
| 73 | [指标底表因子包（12 因子）](73-indicator-factor-pack.md) | — |
| 74 | [结构因子包（摆动点/箱体/缺口/N 字）](74-structure-factor-pack.md) | 73 |
| 75 | [周线重采样与三重滤网因子](75-weekly-triple-screen.md) | 73 |
| 76 | [背离因子（MACD 面积/量价）](76-divergence-factors.md) | 73, 74 |
| 77 | [情绪分与涨停溢价因子](77-emotion-premium-factors.md) | 35 |
| 78 | [A 层趋势回踩策略（S19/S21/S24/S25/S28）](78-a-layer-trend-pullback.md) | 73 |
| 79 | [A 层突破与区间策略（S20/S34/S38）](79-a-layer-breakout-range.md) | 74 |
| 80 | [A 层反转/背离/滤网策略（S26/S27/S30/S33）](80-a-layer-reversal-divergence.md) | 74, 75, 76 |
| 81 | [退出/仓位/仲裁升级](81-exit-sizing-arbitration.md) | 78, 79, 80 |
| 82 | [B 层日线降级战法（S10/S15/S35/S37）](82-b-layer-degraded.md) | 74 |
| 83 | [参数中心与策略库](83-param-center-strategy-library.md) | 78, 79, 80, 81 |

依赖序：73 → 74 → 75/76/77（并行）→ 78/79/80 → 81/82/83。

## M5 报告可信与退出体系（2026-12-05 数据核验后立项）

背景：本地库 39 次回测核验发现旧报告胜率恒 0.5（占位实现）、Sequoia 系 daily 调仓被交易摩擦证伪（-95%~-99.97%）、56 配置 suspend 过滤 0/56。**开工前置：票 73–83 在途工作先提交。**

| # | 票 | 阻塞于 |
|---|---|---|
| 84 | [报告可信度修复：真实胜率、错误留痕、基准落库](84-report-credibility-fixes.md) | — |
| 85 | [Sequoia 重构保留 + 全库配置卫生](85-sequoia-rework-config-hygiene.md) | — |
| 86 | [退出委员会（ExitRules v2）](86-exit-committee.md) | 81 |
| 87 | [退出体系 A/B 实验室](87-exit-ab-lab.md) | 84, 86 |
| 88 | [验证与监控基建（PBO/锚点/成本门禁）](88-validation-monitoring-basics.md) | 84 |

## P9 二次吸收 daily_stock_analysis（用户拍板：Sequoia 重构保留；数据源只接免费）

来源：[daily_stock_analysis](https://github.com/ZhuLinsen/daily_stock_analysis)。P6/P7 已吸收其决策报告/新闻/通知/问股/自选/舆情层，本波吸收剩余能力：MCP 出口、图文推送、多模型、导入补强、策略模板、免费补源。

| # | 票 | 阻塞于 |
|---|---|---|
| 89 | [只读 MCP 服务出口](89-mcp-server.md) | 65 |
| 90 | [推送图片、多模型路由与导入补强](90-push-image-multillm-import.md) | 41, 60, 66 |
| 91 | [策略模板库与免费数据源](91-strategy-templates-free-sources.md) | 83, 60, 65, 04 |

## AI 研究子系统（票 92–125）

需求：`../../../doc/quant/AI策略协作设计/`（设计文档、落地设计、因子请求与解析、风险模型实施）。决策：全量拆票、分阶段实现；Q6 复用现有 ChatClient，不引入 Node/pi-ai；单人审批走降级模式；统计公共模块直接替换旧 DSR 口径；回测/研究禁用前复权。

### 研究 M0：前置修正与地基

| # | 票 | 阻塞于 |
|---|---|---|
| 92 | [研究子系统建表与存量字段迁移](92-ai-research-schema-migration.md) | — |
| 93 | [制度参数时间表接入撮合与费用](93-market-rule-time-table.md) | 92 |
| 94 | [回测与研究禁用前复权](94-backtest-adjust-mode-hfq.md) | 93 |
| 95 | [公司行动在持仓层记账](95-corporate-action-accounting.md) | 94 |
| 96 | [指数成分与行业分类 as-of](96-asof-universe-industry.md) | 92 |
| 97 | [统计公共模块（PSR/DSR/PBO/置换）](97-multiple-testing-core.md) | — |
| 98 | [CPCV、MinBTL、SPA 与退化检测](98-cpcv-minbtl-spa-degenerate.md) | 97 |
| 99 | [数据指纹台账](99-data-fingerprint-ledger.md) | 92 |
| 100 | [研究快照](100-research-snapshot.md) | 92, 99 |

### 研究 M1：因子版本与无模型内核

| # | 票 | 阻塞于 |
|---|---|---|
| 101 | [因子版本表与版本化血缘](101-factor-version-lineage.md) | 92 |
| 102 | [因子值物化与历史回填](102-factor-backfill-jobs.md) | 101 |
| 103 | [配置解析层](103-factor-resolver.md) | 92, 101 |
| 104 | [因子 DSL](104-factor-dsl.md) | 101 |
| 105 | [动作信封与解析](105-action-envelope-parsing.md) | 101 |
| 106 | [动作编译器与权重归一化](106-config-compiler-weights.md) | 103, 104, 105 |
| 107 | [研究编排器](107-research-orchestrator.md) | 92, 105 |
| 108 | [假设登记与证伪闭环](108-hypothesis-lifecycle-dedupe.md) | 105, 107 |
| 109 | [`ai_research_trial` worker](109-research-trial-worker.md) | 106, 107 |

### 研究 M2：发布与界面

| # | 票 | 阻塞于 |
|---|---|---|
| 110 | [发布事务](110-publish-transaction.md) | 103, 106, 107 |
| 111 | [研究核心 API](111-lab-api-research.md) | 107 |
| 112 | [发布/审批/锁箱 API](112-lab-api-publish-lockbox.md) | 110, 111 |
| 113 | [来源标识](113-origin-badges.md) | 92, 110 |
| 114 | [研究项目三页](114-web-lab-core-pages.md) | 111, 113 |
| 115 | [发布中心](115-web-publish-center.md) | 112, 114 |
| 118 | [闭环集成测试](118-research-integration-tests.md) | 109, 112 |

### 研究 M3：因子级联（延后）

| # | 票 | 阻塞于 |
|---|---|---|
| 116 | [因子升级级联](116-factor-rollout.md) | 103, 110 |
| 117 | [因子升级/回填前端](117-web-rollout-backfill.md) | 102, 115, 116 |

### 研究 M4：影子、模型与上线（延后）

| # | 票 | 阻塞于 |
|---|---|---|
| 119 | [开关、文档与上线演练](119-research-docs-switches.md) | 116, 118 |
| 120 | [影子运行与晋级门禁](120-shadow-run-promotion.md) | 110, 112 |
| 121 | [研究 Agent 循环与模型接入](121-model-agent-loop.md) | 105, 107, 109, 111 |

### 研究 M5–M6：风险模型与自动调参（延后）

| # | 票 | 阻塞于 |
|---|---|---|
| 122 | [风险模型估计](122-risk-model-estimation.md) | 92, 96 |
| 123 | [风险模型三用途](123-risk-model-usage.md) | 122 |
| 124 | [贝叶斯优化 + bandit](124-autotune-search-bandit.md) | 109 |
| 125 | [轻量 RL 仓位（仅影子）](125-light-rl-position.md) | 109, 124 |

### 研究里程碑验收

| 里程碑 | 验收票 |
|---|---|
| 研究 M0 前置修正 | 92–100 |
| 研究 M1 快照/DSL/解析/版本 | 101–104 |
| 研究 M2 无模型闭环 + 试发布 | 105–115, 118 |
| 研究 M3 级联预演与回填 | 116, 117 |
| 研究 M4 模型/影子/上线 | 119–121 |
| 研究 M5 风险模型与自动调参 | 122–124 |
| 研究 M6 轻量 RL 影子 | 125 |

范围边界：阶段 4（小资金、Kill Switch、合规红线、真实 TCA）不建票，重启条件写在票 119 与需求文档 9；分钟级撮合、集群调度、端到端深度 RL、实时因子服务明确不做。

## 里程碑验收映射

| 里程碑 | 验收票 |
|---|---|
| M0 数据对账 | 09 |
| M1 因子可算+可重放 | 14, 15 |
| M2 回测可信 | 21 |
| M3 闭环演示 | 26 |
| M4 真实数据闭环 | 27–33 |
| P2 策略厚度 | 34–41 |
| P3 模拟盘 | 42–44 |
| P4 日内 | 45–47 |
| P5 实盘 | 48–50 |
| 数据质量补账 | 51–59 |
| P6 吸收 DSA（通知/仪表盘/新闻/工作台/LLM/Agent/自选股） | 60–66 |
| P7 社区舆情（淘股吧 / 同花顺） | 67–72 |
| P8 战法手册落地 | 73–83 |
| M5 报告可信与退出体系 | 84–88 |
| P9 二次吸收 DSA（MCP/图文推送/多模型/导入/模板/免费源） | 89–91 |

## 并行轨道（06 之后）

数据轨 07→08→09 ∥ 因子轨 10→11→12→13 ∥ 回测轨 16→17，三轨互不阻塞，在 21 汇合。

## 并行轨道（M5/P9）

主线 84→86→87（退出体系）；85、88、89、90 与主线并行；91 收尾（依赖 83/89 相关前置）。

## 范围边界

M0–M3 为 v5 原始 MVP；M4 补齐真实数据链路；P2–P5 按 `../量化系统迭代需求-v2.md` 执行，其中 P3–P5 以仿真/回放验收，真实券商与实时数据接入为显式外部依赖。
