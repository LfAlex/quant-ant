# 01: 工程骨架与工具链

**What to build:** 初始化独立 git 仓库与 Python 工程骨架：pyproject（Python 3.12、numpy≥2.0、pandas<4.0 及全部运行依赖）、quant 包目录骨架（data/factor/strategy/backtest/pipeline/api 空壳）、ruff+pyright+pytest 工具链与 pre-commit 钩子、pydantic-settings 配置基座（.env.example 含 PG DSN/数据目录/推送 webhook）与 loguru 结构化日志。完成后任何人 clone 仓库即可一条命令跑通测试与静态检查。规格：详细设计 §3/§4。

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

- [ ] git 仓库初始化，首次提交含骨架与 .gitignore（忽略 data/、.env）
- [ ] `python -c "import quant"` 成功；pytest 空跑通过（至少 1 个占位测试）
- [ ] ruff check 与 pyright 零报错；pre-commit 安装后可触发
- [ ] .env.example 列全 PG DSN、数据目录、webhook 配置项；Settings 可加载并校验缺失项
- [ ] 依赖清单与详细设计 §4 一致（akshare pin 版本、rqalpha==6.4.1、pandas<4.0 等），requirements 锁小版本
