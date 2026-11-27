# quant-ant 迁移包（2026-11-13）

源环境快照：HEAD `0009a55`（main，无 remote），Linux/WSL2 Ubuntu 20.04.6（内核 6.6.87.2）+ PostgreSQL 12.22 + Python 3.12.15 + Node 18.20.8。
数据库 `quant`：43 张表 / 239 MB / 1,508,425 行；本地 parquet `data/` **2.0 GB**（76,471 个 parquet）。
工作区含 **221 项未提交改动**（187 未跟踪 + 34 修改），全部包含在 worktree 归档里；git bundle 只有已提交部分。
上一包（2026-11-09，HEAD `2cb6dcf`）之后的增量见下节。

## 包内容

| 文件 | 说明 |
| --- | --- |
| `quant-ant-worktree.tar.gz` | 整个工作区 1,125,940,241 字节（1.05 GiB，解出 2.0 GB；含 `.git`、`data/`、221 项未提交改动、三份 requirements 锁、`web/package-lock.json`、`deploy/`；**不含** `.venv`、`.env`、`quant.egg-info`、`__pycache__`、`.pytest_cache`、`.ruff_cache`、`.benchmarks`、`logs/`、`web/node_modules`、`web/dist`） |
| `quant.dump` | PostgreSQL 自定义格式备份（43 张表 + 1,508,425 行，由 PG 12 生成） |
| `quant-ant-history.bundle` | 全部 git 历史到 `0009a55`（备份/可选 clone 源） |
| `README-RESTORE.md` | 本文件 |
| `SHA256SUMS` | 校验和 |
| `verify_migration.py` | 迁移后自检脚本（库表行数、parquet 厚度、API 端点、离线导入解析） |

`.env` 含数据库口令与钉钉 webhook，**未放入包内**；新机器用仓库里的 `.env.example` 重建，需要沿用源机凭据时请另行安全拷贝。

## 相对 2026-11-09 包的新增内容

新增 7 个提交（`c01de95..0009a55`，104 个文件 / +30,955 行），主线是把 `daily_stock_analysis` 的优点吸收成 W1–W5：

- **票 60 W2 通知平台**：多通道路由 + 失败隔离 + 内容去重，落 `notify_log`；日终链路可 `--notify` 推送榜单摘要。
- **票 61 W1 决策仪表盘**：确定性结论卡片（关注/观望/回避 + 关键价位 + 趋势 + 证据），落 `decision_report`（jsonb payload，按交易日一份）。
- **票 62 W3 新闻/公告层**：多源抓取 + 跨源去重 + PIT 新鲜度 + 三态门禁，落 `news_item` / `news_fetch_attempt`。
- **票 63 W4 工作台**：运行监控（`pipeline_run`）、代码/名称/别名补全（`GET /api/symbols/search`）、报告索引页。
- **票 64 LLM 主导分析**：证据包 → 提示词 → 分析师 → 缓存（`llm_analysis`）→ **回主键验证**（`llm_claim_check` / `llm_outcome_check`），日终链路扩到 12 步。
- **票 65 Agent 策略问股**：只读工具集 + 白名单 + 预算护栏 + 会话留痕（`agent_session` / `agent_turn`），前端 `/agent`。
- **票 66 自选股与智能导入**：`watchlist_item` 表 + 文本/CSV 导入四分类（added/existing/unknown/ambiguous）+ 聚合卡片（行情/信号/决策/新闻/LLM），前端 `/watchlist`。
- **票 59 M 节实证**：baostock 封禁按来源 IP 计，换账号绕不过；`ingest_daily` 支持注册账号登录。

数据库新增 10 张表（33 → 43）：`notify_log`、`decision_report`、`news_item`、`news_fetch_attempt`、`llm_analysis`、`llm_claim_check`、`llm_outcome_check`、`agent_session`、`agent_turn`、`watchlist_item`。

## 数据资产清单

PostgreSQL `quant`（43 张表，1,508,425 行）主要成员：

| 表 | 行数 | 最新业务日期 | 表 | 行数 |
| --- | --- | --- | --- | --- |
| `stock_status` | 539,375 | — | `corporate_event_attempt` | 11,846 |
| `daily_valuation` | 321,093 | — | `trade_calendar` | 13,162（1990-12-19 → 2026-12-31） |
| `financial_report` | 207,720 | — | `concept_member` | 10,619 |
| `top_traders` | 166,841 | — | `stock` | 5,912 |
| `corporate_event_source` | 116,350 | — | `sw_industry_map` | 5,221 |
| `corporate_event` | 60,683 | — | `fund_flow` | 5,220 |
| `margin_trading_detail` | 42,255 | — | `limit_pool` | 1,169 |
| `next_day_confirm` | 93 | 2026-10-30 | `strategy_signal` | 270（2026-10-30） |
| `strategy_config` | 24 | — | `factor_registry` | 27 |
| `decision_report` | 1 | 2026-10-30 | `delisting_info` | 337 |
| `notify_log` | 2 | 2026-11-12 | `corporate_event_ruling` | 33 |

空表（源机就是空的，不是搬运丢的）：`news_item`、`news_fetch_attempt`、`llm_analysis`、`llm_claim_check`、`llm_outcome_check`、`agent_session`、`agent_turn`、`watchlist_item`、`board_snapshot`、`manual_override_log`。
→ 迁移后自选股卡片的「近 7 日新闻」「LLM」两列显示 0 / —；日终链路里 `news`、`llm_analysis` 两步会因缺 API Key / 未抓取而跳过或降级，属预期。

本地 parquet（`data/`，2.0 GB，**不在 dump 里**，靠 worktree 归档搬运）：

| 目录 | 体积 | 内容 |
| --- | --- | --- |
| `data/daily` | 1.3 GB / 60,376 文件 | 2007 年起按年分区的日线，5,612 只，**行情主存储（PG 无价格表）**，最新到 2026-10-30 |
| `data/factors` | 737 MB / 15,976 文件 | 26 个因子目录的日度截面 |
| `data/reports` | 8 MB | 回测与验收报告（事件回补分片、qfq 分层抽样） |
| `data/minute` | 1.2 MB | 分钟线 Parquet 回退存储 |
| `data/snapshots` | 544 KB | 指数/板块成分快照 |
| `data/hit_tracking` | 104 KB | 事后胜率追踪 |
| `data/paper`、`data/live` | 少量 | 模拟盘与复核 JSONL（含 `operator` 字段） |
| `data/*_progress.json` | 16 个 | 抓取断点（事件 ak/bs 分片、财务、估值等），续跑用 |

## 1. 传输与解包

把整个目录（或打包后的单个 tar）传到目标机，例如 `~/Downloads`：

```bash
# 源机上（目标机用户/主机自行替换）；断点续传建议 rsync -P
rsync -P ~/space/quant-ant-migrate-20261113/ user@target:~/Downloads/quant-ant-migrate-20261113/
```

解包：

```bash
cd ~ && tar -xzf ~/Downloads/quant-ant-migrate-20261113/quant-ant-worktree.tar.gz && cd ~/quant-ant
git status --porcelain | wc -l      # 应为 221
git rev-parse --short HEAD          # 应为 0009a55
ls data/daily | wc -l               # 日线分区目录数
```

解包后**不要**执行 `git reset` / `git checkout -- .` / `git clean`：221 项未提交改动（含票 60–66 的 DDL 之外的脚本产物、`deploy/`、两份 macOS 锁、`web/package-lock.json`）目前只有这个归档是完整副本。
macOS 上若被 Gatekeeper 隔离：`xattr -dr com.apple.quarantine ~/quant-ant`。

## 2. 准备 `.env`

```bash
cp .env.example .env
```

必填只有数据库连接；其余（LLM / ClickHouse / Redis / webhook / agent 开关）默认关闭，可后补：

```dotenv
QUANT_DATABASE_URL=postgresql://quant:quant@localhost:5432/quant
QUANT_DATA_DIR=data
QUANT_TIMEZONE=Asia/Shanghai
```

- 合规红线判定与新闻窗口都依赖 `Asia/Shanghai`，`QUANT_TIMEZONE` 不要改。
- 若要沿用源机的钉钉推送、baostock 注册账号，请从源机安全拷贝 `.env` 覆盖，不要用示例值上线。
- LLM 分析（票 64/65）需要 `DEEPSEEK_API_KEY` + `QUANT_LLM_ENABLED` / `QUANT_LLM_ANALYSIS_ENABLED` / `QUANT_AGENT_ENABLED`；源机没有配 Key，所以这三块在源机也是关闭状态，迁移不会造成回退。
- 已知小缺口：`QUANT_CLICKHOUSE_SECURE`（分钟线 ClickHouse 可选开关，默认 false）未写进 `.env.example`，不影响启动。

## 3. 安装并恢复 PostgreSQL

目标机装 PG ≥ 12 即可（dump 由 PG 12 生成，恢复到 PG 14/15/16 向后兼容；DDL 不使用任何扩展）。

Linux/WSL（Ubuntu 20.04）：

```bash
sudo apt-get install -y postgresql-12   # 或已有实例
sudo -u postgres psql -c "CREATE ROLE quant LOGIN PASSWORD 'quant';"
sudo -u postgres createdb -O quant quant
pg_restore --no-owner -d "postgresql://quant:quant@localhost:5432/quant" ~/Downloads/quant.dump
```

macOS（Homebrew，PG 16）：

```bash
brew install postgresql@16 && brew services start postgresql@16
export PATH="$(brew --prefix postgresql@16)/bin:$PATH"
psql postgres -c "CREATE ROLE quant LOGIN PASSWORD 'quant';"
createdb -O quant quant
pg_restore --no-owner -d "postgresql://quant:quant@localhost:5432/quant" ~/Downloads/quant.dump
```

预期 43 张表。角色已存在时 `CREATE ROLE` 报错可忽略，密码不对用 `ALTER ROLE quant PASSWORD 'quant';`；5432 被占用则先停旧实例或改端口并同步改 DSN。
**不要**改用 `psql -f scripts/bootstrap_db.sql` 建空库来代替恢复——那只会得到空表，`stock`/`trade_calendar`/`strategy_config` 这些自选股与链路依赖的维表都要重抓。

## 4. 重建 Python 环境

`.venv` 必须重建，不要复制源机软链（`pyvenv.cfg` 与 `include-system-site-packages` 都指向源机路径）。

Linux/WSL：

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip install -e . --no-deps
```

macOS 先判断芯片（`uname -m`：`arm64` / `x86_64`），**不要用 `requirements.lock`**——它是 Linux 冻结产物，锁定 `py-mini-racer==0.6.0` + `akracer==0.0.14`（无 macOS wheel）：

```bash
brew install python@3.12
"$(brew --prefix python@3.12)/bin/python3.12" -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements-macos.lock        # Apple Silicon
# .venv/bin/python -m pip install -r requirements-macos-intel.lock  # Intel
.venv/bin/python -m pip install -e . --no-deps
```

两份 macOS 锁与 11-09 包同源，本次锁文件未变；唯一差别是 Intel 锁剔除 `cvxpy`/`scs` 等优化器链（仅票 40 组合优化用到，缺失时 `quant/portfolio/optimizer.py` 回退等权并记录原因）。

可选 extras：

```bash
.venv/bin/python -m pip install -e '.[dev]'       # pytest / httpx / ruff / pyright / pre-commit
.venv/bin/python -m pip install -e '.[optimizer]' # cvxpy（Apple Silicon 有 wheel）
.venv/bin/python -m pip install -e '.[minute]'    # clickhouse-connect + redis（不装则分钟线走 Parquet 回退）
```

依赖体检结论（打包时逐 import 扫描 `quant/` `scripts/` `tests/` 全部 21 个第三方根模块）：除可选的 `clickhouse_connect` / `redis`（`[minute]` extra，源机未装且代码有回退分支）之外，全部由 `requirements.lock` 覆盖——票 60–66 没有引入任何新依赖。

## 5. 前端

```bash
cd web && npm ci && npm run build      # node 18 实测可用；产物 web/dist（未打包，可再生）
```

开发模式：`npm run dev`（Vite 默认代理到 `127.0.0.1:8000`）。
`web/package-lock.json` 是**未跟踪文件**（从未 `git add`），只有 worktree 归档里有——所以别用 `git clean -fdx` 后重装。

## 6. 启动与验证

```bash
.venv/bin/python -m scripts.run_api --port 8000        # FastAPI + 静态 web/dist
.venv/bin/python -m scripts.run_scheduler               # APScheduler 常驻（票 24）
.venv/bin/python -m scripts.run_pipeline --date 2026-10-30 --notify   # 日终 12 步（需外网；非交易日加 --force）
```

页面（导航 10 项，`/` 自动跳 `/signals`）：`/signals` 选股榜单、`/watchlist` 自选股（票 66）、`/decision` 决策仪表盘（票 61）、`/factors`、`/backtest`、`/strategy`、`/replay`、`/market`、`/workbench` 工作台（票 63）、`/agent` 策略问股（票 65）。
接口冒烟：

```bash
curl -s localhost:8000/healthz
curl -s "localhost:8000/api/watchlist" | head -c 200
curl -s "localhost:8000/api/symbols/search?q=600519" | head -c 200
curl -s "localhost:8000/api/signals?strategy_id=2&date=2026-10-30" | head -c 200
curl -s "localhost:8000/api/reports/index" | head -c 200
```

全量测试基线（源机实测）：

```bash
.venv/bin/python -m pytest -q       # 1192 passed
```

用 `python -m pytest`（把仓库根加进 `sys.path`），直接跑 `.venv/bin/pytest` 会因 `scripts` 是命名空间包而报 `No module named 'scripts'`。

自动化自检（推荐先跑这个，它会打印每一项的实测值与判定）：

```bash
.venv/bin/python ../quant-ant-migrate-20261113/verify_migration.py            # 只读校验，不写业务表
.venv/bin/python ../quant-ant-migrate-20261113/verify_migration.py --with-api  # 追加进程内 API 冒烟（需 httpx）
```

脚本会逐项打印 PASS/FAIL：git HEAD 与未提交改动是否还在、关键第三方库导入、43 张表逐表行数 vs 源机基线、
信号/日历/决策卡片的业务日期、`data/daily` 与 `data/factors` 的 parquet 文件数、自选股导入解析与聚合链路、
以及（`--with-api`）`/healthz`、`/api/watchlist`、`/api/symbols/search`、`/api/signals` 等端点。
新机已经重新跑过抓取时加 `--allow-row-drift`，行数差异只报告不判失败。

## 7. 校验迁移包

Linux/WSL：`sha256sum -c SHA256SUMS`；macOS：`shasum -a 256 -c SHA256SUMS`。

## 本包生成时已做的自校验

- `pg_dump -Fc` 产物 `pg_restore --list` 检查：43 个 `TABLE DATA`。
- 源机新建临时库 `quant_migchk` 实恢复（91 秒，无报错）：**43 张表、1,508,425 行与源库逐表相等（43/43 无差异）**，随后已 `DROP DATABASE`。
- 在恢复出来的临时库 + 包内 `data/` 上跑票 66 聚合链路：`build_watchlist()` 返回 `as_of=2026-11-13`、3 张卡片，行情/信号/决策均有值（`000430.SZ` 信号 rank1 + 决策「关注」、`301428.SZ` 信号 + 决策「观望」、`600519.SH` 仅行情），`missing` 只报 `news`/`llm`（源库这两族本来就 0 行）——即 dump + parquet 在新机上足以直接出卡片。
- `git bundle verify`：完整历史，HEAD `0009a55`。
- worktree 归档**解压回读**（源机 `/tmp`，4 分 08 秒、exit 0、stderr 零字节）：77,804 个条目，
  `git status --porcelain` 与源工作区**逐条一致（221/221）**、HEAD 同为 `0009a55`、parquet 共 76,471 个与源一致，
  `data/daily`、`data/factors`、`data/reports` 各抽一个文件 md5 相同；临时目录已删除。
- 归档条目逐一扫描：`.env`、`.venv`、`web/node_modules`、`web/dist`、`quant-ant/logs/`、`quant.egg-info`、
  `__pycache__`、`.pytest_cache`、`.ruff_cache`、`.benchmarks` **各 0 命中**（`.git/logs/` 是 reflog，随 `.git` 保留）。
- 用源机 venv 对**解包出来的副本**跑 `verify_migration.py --repo <解包目录> --with-api`：**33 项全通过**
  （源工作区本身也是 33/33）。顺带验出一件事：归档不含 `.env`，没做第 2 步时 `create_app` 起得来、
  但每个请求都 500（`Settings.database_url` Field required）——第 2 步是硬前置；自检脚本自己注入 DSN，不受影响。
- 依赖漂移检查：`pip freeze` 110 项 vs `requirements.lock` 109 项，**版本零漂移**（差异仅仓库自身的 editable 安装行）。
- import 覆盖检查：全部第三方根模块均可由锁文件满足，唯二缺失的 `clickhouse_connect` / `redis` 属可选 `[minute]` extra。
- 全量测试基线：`python -m pytest -q` → **1192 passed**（源机实测）；`cd web && npm run build` 通过。

## 注意

- **不要只搬数据库**：行情主存储是 `data/daily/` 的 parquet，PG 内没有价格表。
- `data/live/reviews.jsonl`、`data/reports/` 属本地研究/审计记录，含操作者字段；对外分享前先看一眼。
- 未打包内容（均可再生）：`logs/`（源机 28 MB）、各类缓存、`.venv`、`quant.egg-info`、`web/node_modules`、`web/dist`。
- 票 59 结清情况：baostock 仍有 979 只未跑完，断点文件在 `data/events_bs_*_progress.json`（已随包搬运）。续跑前先探针登录——源机实证封禁按来源 IP 计，换账号也绕不过，封禁未解时不要反复重试：
  `.venv/bin/python scripts/ingest_events.py --all --split 3/4 --label bs_3 --source baostock --resume --fetch-budget-seconds 120`（bs_4 同理）。
- 票 60–66 的代码在源机只做过多轮 1192 项测试 + 真实数据冒烟，**尚未接真实 LLM Key**：票 64/65 的链路在配 Key 前会走「跳过/降级」分支，这是设计内行为。
- `deploy/`（仍未跟踪）：可选 ClickHouse/Redis docker-compose 与 systemd 调度单元，均已随包搬运；systemd 单元里的路径按 `%h/space/quant-ant` 写死，换目录需自行调整。
- 票 48 的 QMT/PTrade 是骨架：无 Windows + 券商授权环境时 `connect()` 只打印前置条件并抛 `GatewayUnavailable`，不会产生真实委托。
- 数据库 DDL 不使用任何 PostgreSQL 扩展，恢复到 PG 14/15/16 无额外依赖。
