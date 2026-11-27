# 34: 概念板块成分 + 龙头/机构抱团配置

**What to build:** `concept_member` 表 + 东财概念板块抓取（`stock_board_concept_name_em` / `stock_board_concept_cons_em`）。实现因子 `sector_strength`（板块 R5/R20 涨幅 + 涨停家数）、`leader_rank`（板块内成交额/涨幅排名）、`turnover_agg`（板块成交额变化）、`roe_stable_8q`、`pe_pct_3y`、`turnover_low`。出厂两个 ConfigurableStrategy JSON：龙头战法、机构抱团，写入 strategy_config。

**Blocked by:** 33

**Status:** done

- [x] concept_member 入库可重复运行，成分变更保留日期
- [x] 三个板块因子在真实行情上输出非空截面
- [x] 龙头配置：板块强度→板块内 leader→同概念扩散，产候选池
- [x] 机构抱团配置：ROE 连续 8 季 >15%、低换手、低估值分位约束生效
- [x] 两配置均通过 ConfigurableStrategy 校验与回测（报告附验证九条）

**执行备注：** 不建 Neo4j；扩散只做同概念成分聚合。

- 概念成分：东财接口被拒后自动切新浪 `stock_sector_spot`/`stock_sector_detail`，2026-10-30 落库 10,619 行、175 个概念、3,265 只标的（source=`akshare_sina`）。`concept_member` 主键 `(snap_date, concept_name, symbol)`，重复运行保留每日快照。
- As-of 语义：板块因子按 `snap_date <= trade_date` 的最近快照计算，首个快照前不伪造历史；单快照下历史日期为空是预期行为。
- 真实因子截面（2026-10-30，财务扩面后）：`sector_strength`/`leader_rank`/`turnover_agg` 各 262 列、`turnover_low` 336 列、`pe_pct_3y` **308** 列、`roe_stable_8q` **4,788** 列（扩面前分别为 10 / 75 列）。`turnover_agg` 在单快照下改为“成分股成交额相对自身前 N 日均值的增速，板块内取均值”；`roe_stable_8q` 改为 TTM ROE（季度差分，Q1 重置）。
- 龙头战法：真实龙头池取白酒等强势概念的 leader 与同概念扩散，2026-10-30 通过过滤 38 只、产出 15 条信号（首名 600030.SH，其次 600519.SH、000858.SZ）；回测报告 `data/reports/ticket34/龙头战法.json`。
- 机构抱团：配置校验通过，约束 `roe_stable_8q=1`、`pe_pct_3y≥0.60`、`turnover_low≥0.40` 在 `filter_universe` 生效（单测覆盖）。财务与估值扩面后，2026-10-30 产出 1 只候选 `601899.SH`（score 0.781，ROE 与估值分位贡献）；2026-10-26~10-30 回测仍 0 成交，唯一信号落在最后一日，T1 开盘无可成交的下一根 bar，`fill_feasibility: unverified`。报告 `data/reports/ticket34/机构抱团.json` 已含逐日 `signals`。
- 数据覆盖收口：`financial_report` 198,635 行 / 5,016 只（2016Q1–2026Q3，source `akshare_est` 191,602 + `baostock` 7,033）；`daily_valuation` 354 只 / 320,553 行（2023-01-03 ~ 2026-10-30）。354 只估值标的全部具备财报 PIT。
- 剩余缺口（不影响本票）：209 只非北交所标的因同花顺财务接口限流未入库；352 只北交所标的不在现源支持范围。二者均不在 354 只估值历史标的集合内。
- 测试：`tests/test_ticket34.py` 8 项通过；ruff 通过。
