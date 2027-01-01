# Quant Ant

面向个人本地研究的 A 股量化工作台。可以从战法模板创建策略，用历史行情回测，再跟踪每日信号和模拟组合，在个股 K 线上核对买卖原因、费用和盈亏。

[快速开始](#快速开始) · [准备数据](#准备数据) · [工作台导航](#工作台导航) · [模拟组合](#模拟组合) · [日终与任务](#日终与任务) · [可选功能](#可选功能) · [开发与测试](#开发与测试)

> 信号代表候选股票、分数或目标权重。回测、模拟组合和 K 线训练均用于研究，结果不构成投资建议，也不代表未来收益。

## 快速开始

使用 Python **3.12**、Node.js **20.19+（20.x）或 22.12+**、npm 和 PostgreSQL。以下示例按 PostgreSQL 16、Bash 或 Zsh 编写，在仓库根目录执行。数据库初始化需要 `psql`，创建角色和数据库需要相应权限。

### 1. 安装依赖

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
npm --prefix web ci
test -f .env || cp .env.example .env
```

使用 uv 时，可用 `uv sync --locked --extra dev` 代替上面的 Python 环境创建和安装步骤，再运行 `source .venv/bin/activate`。后续命令假设已激活该环境。

### 2. 选择数据库起点

**已有备份**　按 [恢复指南](README-RESTORE.md) 恢复 PostgreSQL 和配套的 `data/`，核对 [.env.example](.env.example) 中的路径与连接配置。已有部署升级前先备份，按实际版本核对[研究功能迁移与回滚](doc/design/ai-research-operations.md)。跳过下面的新建步骤。

**全新安装**　以下命令只用于新环境。已有相应角色或库时，跳过对应的创建命令。

```bash
createuser --pwprompt quant
createdb --owner=quant quant
psql -X -h 127.0.0.1 -U quant -d quant -v ON_ERROR_STOP=1 -f scripts/bootstrap_db.sql
psql -X -h 127.0.0.1 -U quant -d quant -v ON_ERROR_STOP=1 -f scripts/check_bootstrap.sql
```

- `bootstrap_db.sql` 用 psql 的 `\ir` 加载其他脚本，请保留完整的 [scripts/](scripts/) 目录。初始化会建立表、角色与菜单等基础记录。股票、历史行情和研究结果需要另行准备。
- `check_bootstrap.sql` 只校验新库的默认分组、菜单授权和配股字段。已有库可能已自定义这些设置。
- 在本地 `.env` 中把 `QUANT_DATABASE_URL` 改成实际连接串，格式为 `postgresql://用户名:密码@127.0.0.1:5432/数据库名`。核对 `QUANT_DATA_DIR`，默认是仓库下的 `data/`。不要提交凭据。

### 3. 启动并登录

```bash
npm --prefix web run build
python -m scripts.run_api --port 8000
```

打开 [本地工作台](http://127.0.0.1:8000)。API 默认启用登录，并在存在 `web/dist/` 时托管前端。**首次访问且库中没有用户**时，页面会提示创建系统管理员，也可以在启动前运行 `python -m scripts.init_admin --username admin`，按提示设置密码。两种方式任选一种。已有用户时直接登录。

另开终端检查数据库连接。

```bash
curl -fsS http://127.0.0.1:8000/healthz
```

返回 `status=ok` 表示 API 能访问数据库。这个检查不验证表结构或行情覆盖。API 进程还会启动任务分发器，恢复旧库后请先核对已有周期任务和通知配置。

## 准备数据

已有完整数据的环境可以直接进入工作台。空库可先做一次小范围导入，检查基础数据和日线读取。以下命令会写入本地数据库或数据目录，行情采集需要访问外部服务。

```bash
python -m scripts.bootstrap_factors --dry-run --json
python -m scripts.bootstrap_factors
python -m scripts.ingest_calendar
python -m scripts.ingest_stock_list
python -m scripts.ingest_daily --symbols 600000.SH 000001.SZ --start 2025-01-01 --end 2025-12-31
```

因子注册只登记定义。两个标的的日线适合检查个股图表，完整选股、基准对照和回测还需要覆盖股票池、指标预热期以及相应数据依赖。

| 研究需要 | 准备入口 |
| --- | --- |
| 交易日与股票范围 | [交易日历](scripts/ingest_calendar.py)、[股票列表](scripts/ingest_stock_list.py)、[退市信息](scripts/ingest_delisting.py) |
| 复权与公司行动 | [分红送转等事件](scripts/ingest_events.py)、[来源覆盖探测](scripts/probe_source_coverage.py) |
| 指数与历史成分 | [指数日线](scripts/ingest_index_daily.py)、[成分快照](scripts/ingest_index_members.py) |
| 财务、估值和行业 | [财务](scripts/ingest_financials.py)、[资产负债表](scripts/ingest_balance_sheet.py)、[估值](scripts/ingest_valuation.py)、[行业](scripts/ingest_industry.py) |
| 市场复盘 | [涨停池](scripts/ingest_limit_pool.py)、[龙虎榜](scripts/ingest_top_traders.py)、[两融](scripts/ingest_margin.py)、[资金流](scripts/ingest_fund_flow.py) |

先在 **数据质量** 查看缺口，再通过 **任务配置** 选择范围补齐。交易日历脚本同时访问 AkShare 和 baostock，某一来源不可用时可能无法完成。日线主备切换的规则不适用于所有脚本。接口限流、封禁或不覆盖某交易所时，保留失败记录，避免把缺失数据解释成零成交或无公司行动。

## 工作台导航

菜单由服务端按角色返回。路由见 [App.jsx](web/src/App.jsx)，功能开关和数据准备也会影响页面可用性。

| 要做的事 | 入口 | 可以查看或操作 |
| --- | --- | --- |
| 了解当天市场 | 每日简报、市场分析、市场量能、复盘归因 | 市场状态、板块表现、个股异动及资金信息 |
| 研究一只股票 | 选股榜单、自选股、个股详情、决策仪表盘 | 因子贡献、入选原因、K 线指标和历史信号 |
| 建立策略 | 战法库、因子管理、策略配置 | 从模板创建草稿，核对因子版本、股票池、调仓和退出条件，保存新版本 |
| 检验策略 | 回测报告、模拟组合、研究笔记 | 对照基准、回撤、成交成本和持仓，记录结论 |
| 做独立练习 | K 线训练 | 双盲训练、模拟买卖、暂存续训、生涯账户与只读回放 |
| 扩展研究 | AI 研究、发布中心、因子升级、因子回填 | 研究快照、试验、审批、版本差异、影子对比和回滚 |
| 跟踪信息 | 社区舆情、AI 复盘看板、智能问股 | 公开帖子、模型分析和只读查询，需配置相应来源 |
| 管理运行 | 任务配置、执行中心、数据质量、提醒中心 | 计划、依赖、执行日志、失败重试、告警与缺口 |
| 管理权限 | 系统管理 | 用户、角色、菜单和日终运行锁 |

### 从模板到回测

1. 在 **战法库** 选择模板并创建草稿，检查所需因子、外部数据和降级说明。
2. 在 **策略配置** 保存版本。在 **任务配置 → 策略回测** 选择区间、股票池、调仓频率、成交时点、初始资金、费用与滑点。
3. 在 **执行中心** 跟踪任务，完成后进入 **回测报告**。先核对行情覆盖、基准和成交明细，再比较绩效。项目用自研撮合引擎计算正式结果，RQAlpha 用于语义对照。
4. 有完整成本快照的历史报告支持“按原成本重跑”。该操作复用历史制度与费用参数，行情、公司行动、因子或代码变化仍可能影响结果。

## 模拟组合

打开 **模拟组合**，选择策略，在 **参与个股** 中点击一行。即使个股已经清仓，也可以查看它的历史成交、持有天数和盈亏。

![模拟组合个股详情，后复权日线上标出两次买入、止盈和调仓卖出，下方列出对应的四笔成交](doc/images/paper-trades.png)

*图中使用演示数据。第一笔交易在 3 月 13 日产生信号，3 月 14 日买入，所以 B 标在 3 月 14 日的 K 线上。*

- **读标记**　红色 B 表示买入，绿色 S 表示卖出，T 表示同一天既有买入也有卖出。虚线标出持仓成本。
- **核对明细**　按成交日对照下方的操作记录，查看信号日、价格、数量、费用、盈亏和交易原因。缺少对应日线的成交会保留在表格中，并提示缺失笔数。
- **调整视窗**　打开时自动展示首笔至末笔可匹配的成交。放大或拖动后，点击 **重置缩放** 返回这段区间。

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

## 日终与任务

**工作台调度**　API 运行时负责分发持久任务。在 `/workbench` 新建配置，在 `/tasks` 查看每次执行、日志和失败原因。周期任务可以设置日期规则、偏移和前置依赖。策略回测只支持立即或单次定时。

| 任务组 | 工作台模板与内部类型 |
| --- | --- |
| 更新基础数据 | 日线数据拉取 `daily_ingest`、板块归属刷新 `board_refresh`、大盘指数刷新 `index_refresh` |
| 准备复盘 | 复盘数据准备 `replay_ingest`、社区舆情采集 `social_ingest`、博主发言监听 `social_watch` |
| 执行策略 | 日终主链路 `daily_pipeline`、策略回测 `strategy_backtest` |
| 验证结果 | 沪深 300 等权锚点 `anchor_check`、策略滚动复验 `walk_forward` |

**命令行调度**　按需选择一种运行方式。若工作台已经安排日终任务，避免对同一时段重复调度。示例日期请换成数据覆盖的交易日。

```bash
# 手动执行一天
python -m scripts.run_pipeline --date 2025-12-30

# 通过调度入口执行一天后退出
python -m scripts.run_scheduler --once --date 2025-12-30

# 独立常驻调度，默认在工作日 15:40 唤醒并核对交易日历
python -m scripts.run_scheduler --hour 15 --minute 40
```

[日终流程](quant/pipeline/daily.py) 按以下顺序执行，部分步骤会根据配置跳过或降级。

| 阶段 | 步骤 |
| --- | --- |
| 数据准备 | `ingest` → `cross_check` → `adjust` |
| 计算与发布 | `factors` → `signals` → `publish` |
| 补充信息与跟踪 | `news` → `confirm` → `hit_tracking` |
| 组合与健康检查 | `paper_portfolio` → `strategy_health` |
| 分析与提醒 | `decision` → `llm_analysis` → `delivery` → `alert_rules` |

运行状态和步骤结果可查 `pipeline_run`，事件日志位于 `logs/pipeline/`。资金流参数 `fund_flow_backfill_days` 接受 0～30 个自然日，0 只处理目标日，正数还会逐股回补此前窗口。全市场回补耗时较长，设置周期任务时注意上游限流。

## 数据口径与检查

- **存储**　原始日线按年度和股票保存在 `data/daily/` 的 Parquet 分区。PostgreSQL 保存用户、交易日历、公司行动、策略版本、任务和结果等。迁移时同时保留数据库和数据目录。
- **复权与可见性**　日线主存储保留原始价，前复权、后复权按需计算。模拟组合使用后复权行情。研究历史截面时核对财报可见日期、股票池成分日期和因子版本。
- **数据异常**　主流程读取日线时会检查成交均价与当日高低价。命中 [异常流动性规则](quant/data/bar_quality.py) 的记录保留估值价格，成交量、成交额和换手率置空。已有缓存与历史报告不会随之自动改写。
- **来源与切换**　[日线编排](quant/data/ingestion/orchestrator.py) 优先使用 AkShare，异常、空结果或精确同步缺日时可尝试 baostock。切换记录见 `logs/source_switches.jsonl`。扩展日线来源时实现 `DailySource`，核对代码格式、日期、成交量和金额单位。

以下命令按需单独执行。锚点依赖指数日线、历史成分和对应个股的完整行情。策略验证与退出实验会运行多组回测，结果保存在 `data/reports/`。

```bash
python -m scripts.audit_daily_bars --year 2025 --vwap-details
python -m scripts.run_anchor_backtest --start 2025-01-02 --end 2025-12-31
python -m scripts.validate_factory --start 2024-01-01 --end 2025-12-31 --skip-external
python -m scripts.run_exit_lab --start 2024-01-01 --end 2025-12-31
```

## 可选功能

常用设置见 [.env.example](.env.example) 和 [Settings](quant/core/config.py)。默认数据目录为 `data`，日志级别为 `INFO`，调度时区为 `Asia/Shanghai`。直接使用 `os.getenv` 的组件请在对应进程的环境中设置变量。改动后重启相关进程。

### 依赖与开关

按需安装 [pyproject.toml](pyproject.toml) 定义的额外依赖。例如，启用自动搜索和表格导入时运行 `python -m pip install -e ".[dev,autotune,imports]"`。

| 可选依赖 | 用途 | 配置或前置条件 |
| --- | --- | --- |
| `optimizer` | CVXPY 组合优化 | 检查求解状态和回退原因 |
| `minute` | ClickHouse、Redis | `QUANT_CLICKHOUSE_HOST`、`QUANT_REDIS_URL`，分钟线也可读取本地 Parquet |
| `browser` | Playwright、浏览器采集与图片通知 | 需要可用浏览器，使用 Chrome 时核对通道配置 |
| `autotune` | Optuna 搜索 | 先配置研究快照、试验次数与预算 |
| `imports` | 表格与 XML 解析 | 按导入入口要求准备列名和文件 |
| `mcp` | 本地只读查询 | 通过 stdio 启动，详见下文 |

- **新闻和社区**　`QUANT_NEWS_PROVIDERS` 可配置 `serpapi,searxng,bocha,tavily`。社区采集默认关闭，按需配置 `QUANT_SOCIAL_CRAWL_ENABLED` 和 `QUANT_SOCIAL_PLATFORMS`。单次公开来源检查可运行 `python -m scripts.ingest_social --platforms ths --symbols 000001.SZ --pages 1 --dry-run`。会访问网络并生成报告，不写入帖子表。公开热榜和浏览器页面的覆盖可能不同。
- **分析与问股**　`QUANT_LLM_ENABLED`、`QUANT_LLM_ANALYSIS_ENABLED`、`QUANT_AGENT_ENABLED` 分别控制解释、分析和问股，默认关闭。模型路由见 [routing.py](quant/llm/routing.py)。使用 DeepSeek 时按需设置 `DEEPSEEK_API_KEY`，本地 Ollama 需单独启动服务并准备模型。通过 `QUANT_LLM_PROVIDERS` 设置尝试顺序，例如 `deepseek,compatible,ollama`。兼容接口使用 `QUANT_COMPATIBLE_BASE_URL`、`QUANT_COMPATIBLE_API_KEY` 和 `QUANT_COMPATIBLE_MODEL`，本地文本模型使用 `QUANT_OLLAMA_MODEL`。
- **通知**　按需配置钉钉、企微、飞书、Telegram、邮件或 Webhook。图片卡片由 `QUANT_NOTIFY_IMAGE` 控制。钉钉图片链接需要可访问的 HTTPS 地址 `QUANT_NOTIFY_IMAGE_URL` 和静态目录 `QUANT_NOTIFY_IMAGE_DIR`，只发布允许对外展示的内容。通道密钥与账号凭据留在本地。

### AI 研究、影子对比与发布

研究、模型调用、发布、影子模拟和因子升级分别受开关控制，默认关闭。先读[研究环境启停与故障处理](doc/design/ai-research-operations.md)，再根据使用范围配置。

1. `QUANT_RESEARCH_AI_ENABLED` 打开研究功能。先用固定快照和无模型候选核对结果。
2. 需要模型时再打开 `QUANT_RESEARCH_MODEL_ENABLED`，核对输入输出单价、试验预算、并发与超时。外部服务可能产生费用。
3. `QUANT_RESEARCH_PUBLISH_ENABLED` 控制研究发布。发布前检查版本差异、回填覆盖与审批记录。
4. `QUANT_RESEARCH_SHADOW_ENABLED` 依赖研究开关、已生效的发布记录和影子日表。日终模拟保存新旧版本的对比结果。页面回退到已有模拟组合时，应区分数据来源。
5. `QUANT_ROLLOUT_ENABLED` 控制因子升级。先预演并核对受影响策略，缺历史数据时先回填。

风险估计需要逐日逐股的 Parquet 面板，包含 `trade_date`、`visible_date`、`symbol`、`industry`、`float_cap`、`return` 和[风格暴露](quant/risk/model.py)。暴露可见日期必须早于收益日。估计命令会保存模型版本，验证命令还需要截止日之后的样本外数据。校准默认关闭。

```bash
python -m scripts.estimate_risk panel.parquet --day 2024-12-31 --style v1 --industry v1
python -m scripts.validate_risk panel.parquet --day 2024-12-31
```

研究结果、真实样本缺口和外部接口限制见[本地验收记录](doc/local-validation-20261231.md)及[后续复核](doc/local-followup.md)。合成数据测试和历史回测不能替代持续的前向观察。模拟组合不向券商下单。

### 本地只读 MCP

可选安装 `uv sync --locked --inexact --extra mcp`。在仓库根目录启动 stdio 客户端，
将命令设为虚拟环境 Python 的绝对路径，参数为 `["-m", "quant.agent.mcp_server"]`，
仅为该进程设置 `QUANT_MCP_ENABLED=1`。默认关闭，无 HTTP 监听。Codex 示例：

```toml
[mcp_servers.quant_ant]
command = "/path/to/quant-ant/.venv/bin/python"
args = ["-m", "quant.agent.mcp_server"]
cwd = "/path/to/quant-ant"
env = { QUANT_MCP_ENABLED = "1" }
```

工具包括 get_signals、get_decision_card、get_factor、get_factor_history、get_news、
get_hit_stats、get_market_overview、get_llm_analysis。查询使用只读事务，审计单独写入
agent_session 和 agent_turn。仅供可信本地客户端使用。每进程共享调用次数、时间与输出预算，
分别由 QUANT_AGENT_MAX_TOOL_CALLS、QUANT_AGENT_TIMEOUT、QUANT_AGENT_MAX_TOKENS 控制。
无模型分词器时按 UTF-8 字节数保守估算输出。服务不接收数据库连接串参数。

## 开发与测试

**前端开发**　保持 API 在 8000 端口运行，另开终端执行 `npm --prefix web run dev`，访问 [Vite 工作台](http://127.0.0.1:5173)。[Vite 配置](web/vite.config.js) 将 `/api`、`/healthz` 和 `/ws` 转发到本地 API。使用后端托管模式时，改动前端后需重新构建。

**局域网预览**　在可信网络中可运行 `scripts/devctl.sh lan`。脚本会启动或复用 API，并重启前端。此时 Vite 监听 `0.0.0.0`，同网段设备可通过代理访问后端。请先完成管理员初始化，保留登录保护，不要将开发服务开放到公网。

**测试环境**　数据库集成测试会写入数据。使用独立测试库，按新库步骤初始化，将独立测试库的连接串保存到当前终端变量 `QUANT_TEST_DATABASE_URL`。下面的命令仅为 pytest 进程覆盖数据库连接和数据目录。未连接测试库时部分用例可能跳过，检查 pytest 末尾的跳过原因。

```bash
QUANT_DATABASE_URL="${QUANT_TEST_DATABASE_URL:?请先指定独立测试库}" QUANT_DATA_DIR="$(mktemp -d)" python -m pytest -q -rs -W error
ruff check quant scripts tests
ruff format --check quant scripts tests
pyright
npm --prefix web test
npm --prefix web run build
```

[持续集成](.github/workflows/checks.yml) 检查 Python 格式和类型、选定的回测与数据库回归、前端测试及构建。数据库任务在临时 PostgreSQL 16 上连续初始化两次，并执行新库断言。本地全量 pytest 覆盖范围更广。

### 代码地图

| 目录 | 职责 |
| --- | --- |
| [quant/data](quant/data/) · [quant/factor](quant/factor/) · [quant/strategy](quant/strategy/) | 摄取与查询、因子计算、策略配置与版本 |
| [quant/backtest](quant/backtest/) · [quant/portfolio](quant/portfolio/) · [quant/risk](quant/risk/) | 撮合、绩效、模拟组合、优化与风险模型 |
| [quant/pipeline](quant/pipeline/) · [quant/tasks](quant/tasks/) · [quant/notify](quant/notify/) | 日终编排、任务分发、通知与投递记录 |
| [quant/research_ai](quant/research_ai/) · [quant/replay](quant/replay/) | 研究试验、发布与历史回放 |
| [quant/api](quant/api/) · [web/src](web/src/) | FastAPI 路由、数据模型和 React 工作台 |
| [scripts](scripts/) · [tests](tests/) · [doc/tickets](doc/tickets/) | 运维脚本、后端测试、需求与验收条件 |

### 进一步阅读

- [领域术语与数据口径](CONTEXT.md) · [恢复指南](README-RESTORE.md)
- [量化选股与大模型研究闭环](doc/design/模型研究闭环与优化记录.md) · [流程图](doc/diagrams/model-research-loop.svg) · [Mermaid 源文件](doc/diagrams/model-research-loop.mmd)
