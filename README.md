# quant-ant

A 股量化选股、回测、市场复盘与 K 线双盲训练工具，面向**个人本地研究**。

项目围绕“数据摄取 → 因子与策略 → 信号与回测 → 复盘与追踪”组织研究流程，并提供本地 Web 工作台。信号只表示候选池、打分或权重，不是下单指令；回测和训练结果不构成投资建议，也不代表未来收益。

## 功能清单

- **数据摄取与质量管理**：交易日历、股票与退市信息、原始日线、除权除息事件、PIT 财务、估值、行业、资金流、涨停池、龙虎榜和两融数据；支持增量同步、缺口回补、双源切换记录及质量检查。
- **因子与策略研究**：因子注册表、去极值/标准化/中性化预处理、因子贡献、策略版本与数据快照血缘、日终 TopN 候选池及入选原因。
- **回测与事后追踪**：自研撮合引擎用于正式绩效，rqalpha 用于规则语义对照；支持成交时点、费用、滑点、调仓频率、退市强平、基准锚点和多持有窗事后超额收益追踪。
- **市场复盘**：涨停池、龙虎榜、两融、资金流与市场分析，为候选池提供复盘归因和确认信息。
- **本地 Web 研究工作台**：选股榜单、自选股及文本/CSV 导入、个股详情、决策仪表盘、因子管理、策略配置、回测报告、报告索引和任务执行中心。
- **K 线双盲训练**：隐藏股票身份与未来行情，支持日/周/月、分时和分钟视图、模拟买卖、暂存续训、只读回溯及跨局生涯账户。
- **持久任务配置**：立即、单次和周期执行，前置依赖、工作单元进度、日志、取消、失败重试和历史执行记录。
- **可选通知与 AI 辅助**：钉钉、企业微信、飞书、Telegram、邮件和通用 Webhook；可选 LLM 解释、LLM 主导分析及只读 Agent 问股，默认均关闭。

## 技术栈与架构

| 层次 | 主要技术 | 职责 |
| --- | --- | --- |
| 前端 | React 18、Vite 8、Ant Design 5、ECharts、KLineCharts | 研究页面、图表、训练交互与任务配置 |
| API | FastAPI、Uvicorn、WebSockets | 本地 REST/WebSocket 服务及前端静态产物托管 |
| 研究计算 | Python 3.12、NumPy、pandas、Polars、PyArrow、DuckDB、rqalpha | 数据计算、因子、策略、回测与验证 |
| 调度与任务 | APScheduler、PostgreSQL 持久任务表 | 日终调度、周期配置、依赖、执行记录与重试 |
| 存储 | PostgreSQL、Parquet | PG 保存业务元数据与研究结果；Parquet 保存日线等本地数据资产 |
| 可选基础设施 | ClickHouse、Redis | 分钟线存储与读缓存；均有回退或禁用路径 |
| 外部数据 | AkShare、baostock | AkShare 主源，baostock 补源；按适配器统一数据口径 |

```text
AkShare / baostock / 可选新闻源
              │
       IngestionAdapter 与主备编排
              │
       ┌──────┴──────┐
       │             │
  Parquet 数据    PostgreSQL
  （日线主存储）   （维表、因子、策略、任务、结果）
       │             │
       └──────┬──────┘
              │
     因子 / 策略 / 回测 / 日终主链路
              │
         FastAPI ── React Web
```

关键存储口径：

- 日线行情主存储是 `data/daily/` 下的 Parquet，**PostgreSQL 中没有日线价格表**；迁移或备份时不能只复制数据库。
- 系统只持久化原始价；前复权、后复权由复权引擎在运行时计算，不写回行情主存储。
- 财务因子按 PIT 口径取数，数据在“公告日 + 1 交易日”后才可用。
- 策略版本绑定数据快照、因子版本、预处理与优化参数及随机种子，用于历史重跑和血缘追踪。

## 目录结构

```text
quant-ant/
├── quant/                    # Python 核心包
│   ├── api/                  # FastAPI 应用、请求模型与查询仓储
│   ├── data/                 # 数据模型、存储、摄取适配器与主备编排
│   ├── factor/               # 因子引擎、注册与预处理
│   ├── strategy/             # 策略配置、信号与版本管理
│   ├── backtest/             # 撮合、绩效、对照与命中追踪
│   ├── pipeline/             # 日终主链路与调度
│   ├── tasks/                # 持久任务配置、执行与复盘任务
│   ├── replay/               # 复盘归因
│   ├── portfolio/            # 组合优化与实验
│   ├── trading/              # 模拟盘、OMS 与交易网关边界
│   ├── notify/               # 多通道通知与投递留痕
│   ├── llm/                  # 默认关闭的可选 LLM 解释与分析
│   ├── agent/                # 默认关闭的只读 Agent 问股
│   └── core/                 # 配置、数据库与日志
├── scripts/                  # 可独立运行的摄取、验证、启动脚本及建库 DDL
├── web/                      # React/Vite 前端与 Vitest 测试
├── tests/                    # pytest 测试
├── doc/                      # 设计、功能说明与研发记录
├── deploy/                   # 可选部署单元及 ClickHouse/Redis 配置
├── data/                     # 本地 Parquet、报告与进度文件（Git 忽略）
├── pyproject.toml            # Python 依赖、Ruff、pytest 与 Pyright 配置
├── .env.example              # 环境变量模板
├── CONTEXT.md                # 项目领域术语
└── README-RESTORE.md         # 历史迁移包恢复说明
```

## 环境要求

- **Python**：`>=3.12,<3.13`。
- **Node.js**：`^20.19.0 || >=22.12.0`，并配备 npm；该约束来自当前 Vite 8 的运行引擎。
- **PostgreSQL**：新环境按项目模板使用 **16 或更高版本**，并准备 `psql`、`createdb` 等客户端工具。
- 本地抓取和日终链路需要访问外部数据源；首次空库部署并不自带完整行情与研究数据。

> 如果使用的是已有迁移包，数据库备份格式、锁文件选择和恢复兼容性以 [README-RESTORE.md](README-RESTORE.md) 为准，不要把其中的历史快照基线当作当前数据量或测试数量。

## 安装

以下命令均在仓库根目录执行。

### 1. Python 环境

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e '.[dev]'
```

`dev` extra 包含 pytest、httpx、Ruff、Pyright 和 pre-commit。其他可选依赖：

```bash
.venv/bin/python -m pip install -e '.[optimizer]'  # cvxpy 组合优化
.venv/bin/python -m pip install -e '.[minute]'     # ClickHouse 客户端与 Redis
```

仓库同时保留 Linux 与 macOS 的 requirements 锁文件；迁移环境需要按平台和锁文件重建时，参见 [README-RESTORE.md](README-RESTORE.md)。

### 2. 配置文件

```bash
cp .env.example .env
```

至少检查数据库 DSN。示例中的账号、密码和地址只适用于本地开发，不应作为共享或公开环境的凭据。

### 3. 前端依赖

```bash
npm --prefix web ci
```

## 环境变量

完整模板见 [.env.example](.env.example)。常用配置如下：

| 变量 | 默认值/状态 | 说明 |
| --- | --- | --- |
| `QUANT_DATABASE_URL` | 必填，无可用默认连接 | PostgreSQL DSN，例如本地 `postgresql://quant:quant@localhost:5432/quant` |
| `QUANT_DATA_DIR` | `data` | Parquet 数据目录，可写仓库相对路径或绝对路径 |
| `QUANT_LOG_LEVEL` | `INFO` | 支持 `TRACE/DEBUG/INFO/WARNING/ERROR` |
| `QUANT_TIMEZONE` | `Asia/Shanghai` | 日终调度与交易日判断时区 |
| `QUANT_DINGTALK_WEBHOOK_URL` | 空，禁用 | 钉钉告警和榜单推送；加签密钥等其他通道见模板 |
| `QUANT_BAOSTOCK_USER_ID` / `QUANT_BAOSTOCK_PASSWORD` | 空，匿名共享身份 | 可选 baostock 注册账号 |
| `QUANT_NEWS_PROVIDERS` | 空，新闻步骤跳过 | 可选 `serpapi,searxng,bocha,tavily`，按顺序尝试 |
| `QUANT_LLM_ENABLED` | `0` | LLM 解释开关 |
| `QUANT_LLM_ANALYSIS_ENABLED` | `0` | LLM 主导分析开关 |
| `QUANT_AGENT_ENABLED` | `0` | Agent 问股开关 |
| `DEEPSEEK_API_KEY` | 空 | 上述 DeepSeek 能力所需密钥，只从环境读取 |
| `QUANT_CLICKHOUSE_HOST` 等 | 空 | 可选分钟线 ClickHouse 配置 |
| `QUANT_REDIS_URL` | 空，禁用 | 可选分钟线读缓存 |

未配置通知渠道、新闻源或 AI 开关时，对应功能保持禁用、跳过或降级，不影响核心本地研究链路。

## 数据库初始化

### 新建空库

以下示例创建本地角色和数据库，再执行幂等 DDL：

```bash
psql postgres -c "CREATE ROLE quant LOGIN PASSWORD 'quant';"
createdb -O quant quant
PGPASSWORD=quant psql -h 127.0.0.1 -U quant -d quant -f scripts/bootstrap_db.sql
```

如果角色或数据库已存在，不要重复创建；按实际本机账号、端口和 DSN 调整命令。DDL 位于 `scripts/bootstrap_db.sql`，可重复执行，但空库初始化只建立表结构与少量基础种子，**不会自动填充**股票、交易日历、策略配置、历史行情等完整研究数据。

### 恢复已有迁移包

有 `quant.dump` 和配套 `data/` 时，应优先按 [README-RESTORE.md](README-RESTORE.md) 恢复，而不是用空库 DDL 替代。尤其要同时保留 PostgreSQL 与 Parquet 数据；仅恢复 dump 不会得到日线行情主存储。

## 启动服务

### 后端 API

```bash
.venv/bin/python -m scripts.run_api --port 8000
```

- 地址：`http://127.0.0.1:8000`
- 健康检查：`http://127.0.0.1:8000/healthz`
- 默认在 `web/dist` 存在时托管前端静态产物；可用 `--static-dir` 和 `--data-dir` 覆盖路径。
- 服务固定监听 `127.0.0.1`，没有鉴权，不应直接暴露到局域网或公网。

### 前端开发服务

保持后端运行，再执行：

```bash
npm --prefix web run dev
```

Vite 监听 `http://127.0.0.1:5173`，将 `/api`、`/healthz` 代理到 `127.0.0.1:8000`，并代理 `/ws` WebSocket。

同一 Wi-Fi 下的 iPad / 手机访问，使用局域网模式（Web 监听 `0.0.0.0`，API 仍只监听本机并由 Vite 代理）：

```bash
scripts/devctl.sh lan
```

命令会启动或复用本机 API，重启前端并打印形如 `http://192.168.x.x:5173` 的访问地址；连不上时先允许 macOS 防火墙放行 node。

### 后端托管前端

```bash
npm --prefix web run build
.venv/bin/python -m scripts.run_api --port 8000
```

构建产物为 `web/dist`，随后只需访问后端端口 `8000`。

### 日终调度与手动主链路

```bash
# 常驻调度：周一至周五 15:40 唤醒，再按交易日历决定是否执行
.venv/bin/python -m scripts.run_scheduler

# 自定义唤醒时间
.venv/bin/python -m scripts.run_scheduler --hour 16 --minute 0

# 立即执行一次后退出
.venv/bin/python -m scripts.run_scheduler --once --date 2026-10-29

# 手动执行日终主链路；非交易日默认拒绝，确有需要可加 --force
.venv/bin/python -m scripts.run_pipeline --date 2026-10-29
```

调度时区默认取 `QUANT_TIMEZONE`。主链路依次执行 `ingest → cross_check → adjust → factors → signals → publish → news → confirm → hit_tracking → decision → llm_analysis → delivery`；运行状态和逐步结果写入 `pipeline_run`，事件日志写入 `logs/pipeline/`。

## 测试与代码质量

```bash
# 后端测试
.venv/bin/python -m pytest -q

# Ruff 静态检查与格式检查
.venv/bin/ruff check quant scripts tests
.venv/bin/ruff format --check quant scripts tests

# Pyright；检查范围由 pyproject.toml 配置
.venv/bin/pyright

# 前端 Vitest
npm --prefix web test

# 前端生产构建
npm --prefix web run build
```

后端测试使用 `python -m pytest`，确保仓库根目录进入 `sys.path`。本文不预设测试通过数量、覆盖率或生产性能结论，结果以本地实际运行为准。

## 工作台任务

打开 `/workbench` 创建命名任务配置，在 `/tasks` 查看每次实际执行。任务模板如下：

| 模板 | 用途 | 关键参数与限制 |
| --- | --- | --- |
| `daily_ingest` | 日线数据拉取 | 指定股票或全市场、日期区间、1～4 路并行；全市场需二次确认；周期任务默认回补 30 个自然日 |
| `replay_ingest`（复盘） | 复盘数据准备 | 渠道为 `limit_pool` 涨停池、`top_traders` 龙虎榜、`margin` 两融；支持日期区间和周期回补 |
| `daily_pipeline` | 日终主链路 | 目标交易日、手动/计划模式、非交易日强制执行、资金流回补窗口 |
| `strategy_backtest`（回测） | 策略回测 | 单策略或全部策略、股票范围、回测区间、调仓频率、成交时点、费用、滑点和初始资金；仅支持立即或单次定时 |

通用能力：

- 除回测外，模板支持立即、单次、每日、每周和每月配置；周期执行按 `Asia/Shanghai` 计算。
- 周期目标日期可选交易日、自然日、工作日或固定日期，并可配置日期偏移。
- 可设置前置任务依赖；前置成功且覆盖本次目标范围后才执行。
- 日线与复盘任务支持自动重试；新建日线配置默认失败重试 3 次、间隔 300 秒。
- “立即执行”生成独立执行记录，不推进周期配置原有的下次计划时间。

任务模板共用的整数范围校验集中在 `quant/core/params.py` 的 `bounded_int`；新增任务参数时应复用该入口，明确最小值、可选最大值和调用方默认值，避免布尔值或非整数小数被静默转换。

### 资金流回补窗口

`daily_pipeline` 的 `fund_flow_backfill_days` 只接受 **0～30 的整数自然日**：

- `0`：仅处理目标日。
- `30`：处理目标日及此前 30 个自然日。
- 大于 `0` 时会进行全市场逐股请求，耗时随范围增加；周期任务每次执行都会按该窗口回补，因此应按数据源限流和实际运行成本谨慎设置。

## K 线训练快捷键

在活跃训练页且焦点不在输入控件中时：

| 按键 | 操作 |
| --- | --- |
| `B` | 全仓买入 |
| `Shift+B` | 半仓买入 |
| `S` | 全部卖出 |
| `Shift+S` | 半仓卖出 |
| `Enter` | 观望并推进 |

也可以点击买入或卖出按钮，从菜单选择全仓、半仓、三分之一仓或四分之一仓；点击主按钮只打开菜单，不会先提交一笔全仓交易。按键重复、输入框/文本域/下拉框/可编辑区域，以及带 `Ctrl`、`Cmd` 或 `Alt` 的组合键不会触发快捷交易；只读回溯和已结束训练也不会执行操作。训练使用模拟账户，不连接真实交易网关。

## 数据源与扩展点

### 主源与补源

日线摄取由 `SourceOrchestrator` 编排：

1. 优先调用 `AkShareAdapter`。
2. 主源异常、返回空数据，或精确同步时缺少预期交易日，则记录原因并尝试 `BaostockAdapter`。
3. 精确同步可只合并补源缺失的交易日；主备均失败时显式报错。
4. 切换事件记录到 `logs/source_switches.jsonl`；并行 worker 使用独立日志目录。

该主备机制不等于所有外部接口都有相同覆盖或自动降级保证。不同数据类别仍取决于各自适配器、上游覆盖范围和字段口径。

### 新增数据源的 seam

完整摄取能力可复用 `quant/data/ingestion/base.py` 中的 `IngestionAdapter` 协议；只接入日线主备编排时，实现 `quant/data/ingestion/orchestrator.py` 中更小的 `DailySource` 协议，并注入 `SourceOrchestrator`：

1. 新建适配器并实现所需的协议方法，统一日期、代码、字段和单位口径。
2. 保持原始 OHLCV 语义，不在摄取层偷偷写入复权价。
3. 将适配器注入主备编排或在对应数据链路中组合使用，并保留来源及失败记录。
4. 为字段别名、空数据、异常、限流和主备切换补充测试。

外部接口的可用性、字段结构、历史深度与限流策略不受项目控制。baostock 未配置账号时使用匿名共享身份；其限流封禁按来源 IP 计，换账号不能绕过，命中封禁后不应反复重试。

## 安全与能力边界

- **凭据安全**：`.env` 已被 `.gitignore` 忽略。数据库密码、Webhook、加签密钥、SMTP 密码、新闻源密钥、`DEEPSEEK_API_KEY` 和 baostock 凭据只放本地环境，不提交仓库、不写入日志或分享截图。公开分享前还应检查 `data/reports/`、`data/live/` 等本地研究记录。
- **本地服务边界**：API 无鉴权且只监听 `127.0.0.1`；不要通过简单改绑地址把它当作多用户或公网服务。
- **外部数据限制**：AkShare、baostock 和可选新闻源需要网络，并受上游许可、覆盖、接口变更与限流影响。项目不承诺离线完整数据、实时性、生产可用性或抓取性能。
- **可选 LLM/Agent**：三个开关默认关闭，关闭时不发起对应外部调用；Agent 关闭时 `/api/agent/*` 返回 503。密钥仅从环境变量读取。LLM 内容用于展示、解释和复盘，不进入信号、回测或交易决策路径。
- **ClickHouse/Redis**：均为分钟线可选设施，未安装 `[minute]` 依赖或未配置时，分钟线使用 `data/minute/` Parquet 回退，Redis 缓存保持禁用；它们不替代必需的 PostgreSQL。
- **实盘通道**：默认 dry-run，不连接任何交易网关。QMT/PTrade 仅为最小验证骨架，需要各自券商环境与授权；没有满足前置条件时不会产生真实委托。

## 领域与迁移文档

- [量化选股与大模型研究闭环](doc/design/模型研究闭环与优化记录.md) · [流程图](doc/diagrams/model-research-loop.svg) · [Mermaid 源文件](doc/diagrams/model-research-loop.mmd)
- [CONTEXT.md](CONTEXT.md)：因子、信号、PIT、复权、版本血缘、成交时点、双引擎对照和事后追踪等项目术语。
- [README-RESTORE.md](README-RESTORE.md)：既有迁移包的恢复流程、平台锁文件选择和注意事项。该文档包含特定日期的历史快照信息，当前环境与数据规模应以实际检查为准。
