# 57: 榜单落库不可重入——重算后旧行不清，库里长出幽灵持仓

**What to build:** 让 `strategy_signal` 里「某策略某日的榜单」是**一个集合**而不是**一段追加日志**：重算并重新发布之后，库里那一天的行集必须逐符号等于新榜单，掉出去的行消失；并且「库里行集 ≠ 本次发布行集」这类不一致在写入当场就报错，而不是等到周报/胜率回填时才发现多了一只从没进过榜的股票。

**Blocked by:** 18（`save_signals` 与 `strategy_signal` 的本义）；33（新鲜度门禁该看的是集合而非「有没有行」）；39/22（报告与胜率回填是最先受害的读侧）；56（暴露渠道——修复换手率口径后需要重跑发布，而本缺陷使"重跑"不可安全执行）

**Status:** done（整集替换 + 写后门禁 + 集合级新鲜度 + 清账脚本全部落地并实测；票面基线 31→30 行兑现；2026-10-30 已重跑发布，173 条与只读复算逐位对上；两处自身判定缺陷在实测中当场纠正，见「落地中改掉的两个自身缺陷」）

## 现象（全部为实测，2026-11-03，真实库）

`quant/strategy/store.py:237-246` 的写入是 upsert：

```sql
ON CONFLICT (strategy_id, trade_date, symbol) DO UPDATE SET
  score = EXCLUDED.score, weight = EXCLUDED.weight, ...
```

它只覆盖**同 key** 的行，从不删除**新榜单里不存在**的行。全仓没有任何按日的清理：`grep -i "delete\s+from\s+strategy_signal"` **无匹配**。而 `quant/strategy/store.py:230` 的注释写的是「同 key 覆盖，幂等」——幂等只对「把同一份榜单再放一遍」成立，对「重算出一份**不同的**榜单」不成立。

实测抓到一例（2026-10-30，多因子综合v1 `strategy_id=14`）：

| 事实 | 数值 | 出处 |
|---|---|---|
| 库里该策略该日的行数 | **31** | `SELECT count(*) … strategy_id=14 AND trade_date=2026-10-30` |
| 这些行的插入时刻分成 | **2 次运行**：`2026-11-02 20:06:48` 30 行 + `2026-11-03 16:24:39` 1 行 | `created_at` 聚合（`min/max` + 分钟桶去重计数） |
| 11-03 那次重算的真实榜单 | **30 条**，第 30 名 `603901.SH score=0.9579` | 只读复算 `scripts/audit_filter_funnel.py --date 2026-10-30 --strategy 多因子综合v1 --show-list 40` → `logs/funnel_after56_s14.txt` |
| 两次榜单的重合度 | 11-02 的 30 只 ∩ 新榜 30 只 = **29** | 集合并查 |
| 新榜有、库里没有的 | **0**（新榜全部落进去了） | 同上 |
| 库里有、新榜没有的（幽灵） | **1 只：`301606.SZ`**，score `0.959096`、weight `0.033333`、created_at 11-02 | 同上 |

即：11-03 重新发布时，`603901.SH` 挤进榜单（新增 1 行），上一版第 30 名 `301606.SZ` 掉出榜单却**留在库里** ⇒ 库里成了「新榜 30 行 + 幽灵 1 行」。

`created_at` 之所以能当法医证据，正是因为 upsert 不碰它：同一 (strategy, date) 内出现多个 `created_at` 时刻 ⇒ 那天被发布过不止一次，且行数没跟着收缩。

## 后果已经在库里

1. **权重和破了。** 按配置聚合 `sum(weight)`（2026-10-30 全 8 个有榜配置）：
   `#2 0.999990｜#14 1.033323｜#15 0.999990｜#16 0.999990｜#17 1.000005｜#21 1.000000｜#24 0.100000｜#25 0.800000`。
   只有 #14 是异常：31 行都带 `0.033333 = 1/30`（上一次发布时的榜长），幽灵行还抱着旧榜的仓位权重 ⇒ 库里读出来的榜**超配 3.33%**。
   注意 #25/#24 的 `≠1` **不是**本缺陷：权重由组合优化器给出（`quant/strategy/engine.py:315-325` `solve_portfolio`），候选不足或 `max_positions` 上限都会让和不足 1；所以门禁必须比「行集相等」，不能把 `sum(weight)==1` 当普适不变式。
2. **读侧不修反而放大。** `get_signals` 是 `ORDER BY score DESC, symbol` 再 `enumerate(…, start=1)` 重新编号（`quant/strategy/store.py:269,285`）。幽灵 `301606.SZ` 的 score `0.959096` 正好落在真实 #29（`605488.SH` 0.959701）与真实 #30（`603901.SH` 0.957922）之间 ⇒ `GET /api/signals`（`quant/api/app.py:167-172` → `quant/api/repository.py:365-377`，rank/score/weight 原样透出、无归一化）给出 31 行、`603901.SH` 显示成第 31 名，而它发布时是第 30 名。
3. **报告把幽灵当持仓。** `quant/reporting/report.py:131-142` 用「本期 vs 上期**符号集合**差」算 `signal_changes`、`signal_count=len(period_rows)`（`report.py:163`），PDF 同源（`quant/reporting/pdf.py:265`）⇒ 周报会把 `301606.SZ` 报成本期持有/变动，`signal_count` 多 1。
4. **胜率分母被污染。** `quant/backtest/hit_tracking.py:863` 按 `strategy_id, trade_date, symbol` 全量读出来逐只回填事后结果，`UPDATE`（`hit_tracking.py:829`）也覆盖幽灵行 ⇒ 票 22 的命中率里混进一只「库里在、榜上没有」的票。
5. **确认与分钟线一起跟着错。** `quant/strategy/confirm.py:474-476`、`scripts/ingest_minutes.py:45` 都只取符号集合 ⇒ 给幽灵票做次日确认与分钟线准备。
6. **新鲜度门禁看不见。** `quant/pipeline/freshness.py:276-281` 取 `count(*)` 后只判 `counts.get(sid, 0) == 0`，从不比期望长度或期望集合 ⇒ 幽灵行、以及下面那条「空榜写不进去」的情形，都静默通过。

不受影响的（免得误判严重度）：回测与 OMS 读的是内存信号（`quant/backtest/strategy_runner.py:493,573`；`quant/trading/oms.py` 不碰 `strategy_signal`），钉钉推送用 `ctx.signals` 的计数（`quant/pipeline/daily.py:418,534`）。所以这是**记录层失真**，不是成交层失真——但记录层正是胜率与报备的取数处。

## 同源的第二个洞：空榜根本写不进去

`quant/strategy/store.py:231-232` 在 `signals` 为空时 `return 0` 早退。于是一次「候选归零」的重跑（票 53 体检里 `机构抱团` v2 正是这种：阈值后 0）会**把上一次的旧榜原样留在库里**，而新结论是空榜——库里与引擎结论相反，且没有任何报错。集合替换语义必须能表达「今天榜是空的」。

## 为什么票 56 修复后没有直接重跑发布

票 56 把换手率口径统一之后，`机构抱团` 的榜从 8 条变成 18 条（只读复算：`logs/funnel_after56.txt`，7 个 active 配置合计 **173** 条 vs 库里 **164** 条，差额全部来自该配置）。若不先修本票就重跑，旧 8 行与新 18 行会并成一张来历不明的榜（重合度未知，权重还是旧的），**比空榜更难归因**。所以票 56 只做了只读复算并把结论写进票 53；重跑发布排在本票之后。

## 验收条件

- [x] **集合替换语义**：`save_signals(conn, strategy_id, trade_date, signals)`（`quant/strategy/store.py:248-318`）改为「upsert 本次榜单 → `DELETE … AND NOT (symbol = ANY(%s))` 清掉不在新榜的旧行」（`store.py:292-299`），同一 `conn` 事务内完成，返回 `BoardWrite(strategy_id, trade_date, inserted, deleted)`（`store.py:230-241`）。
  **与票面的偏差（有意）**：票面给了「先删后插」和「插入后按集合差删除」两种实现，选了后者。原因是先删后插会把仍在榜的行一起删掉，而 `entry_date`/`entry_price`/`hit_summary`（票 22/36 事后回填）与 `created_at`（本票用来做事后法医的字段）只挂在行上——重放一次发布就会把历史回填清空。`store.py:256-260` 的注释写明这一点，原来那句「同 key 覆盖，幂等」已改成「整集替换」并说明幂等的确切范围。
  入口前置校验（新增，票面未要求但顺手钉住）：榜单里混进其他 `trade_date` 的标的、或同一标的出现两次 ⇒ 直接 `ValueError`（`store.py:262-267`），否则 `NOT (symbol = ANY(%s))` 的集合差语义本身就不成立。
  空榜不再早退：`store.py` 原来 `if not signals: return 0` 的分支已删除，空列表走同一条路径 ⇒ `DELETE` 清掉那天的全部行（实测见下方 (b)）。
- [x] **写后自洽断言**：`store.py:300-313` 在同一事务末尾回读 `SELECT symbol FROM strategy_signal WHERE strategy_id=%s AND trade_date=%s`，与本次符号集合做**集合相等**比较，不等则抛 `BoardMismatch`（`store.py:244`），错误信息点名两侧差集样本与 `strategy_id/trade_date`。`sum(weight)` 不进门禁，只作为诊断（票面已论证 #25=0.8、#24=0.1 是优化器正常输出）。
- [x] **历史清账脚本** `scripts/audit_signal_ghosts.py`：默认只读。按 `HAVING count(DISTINCT created_at) > 1` 找「同一天被写过多次」的分区，联 `strategy_config` 取名/版本，联 `pipeline_run.steps` 里 publish 步骤的 `published` 计数（`_published_counts`）得期望榜长，打印 `库里行数｜写入时刻数｜sum(weight)｜等权｜publish 记录｜判定`。
  判定分三档（`GhostPartition.proven/verdict/needs_attention/describe`）：**可证多写**（库里行数 > publish 记录）／**需要处理**（publish 记录拿不到 ⇒ 不可判定，按「未验证 ≠ 通过」仍然非零退出）／**多次写入但榜没变宽**（行数与 publish 一致，只是重放过，不动）。`--apply` 才重算并整集替换，且只替换被标记的分区；`--apply` 必须配 `--date`。退出码：有需要处理的分区或重算失败 ⇒ 1。
- [x] **回归测试** `tests/test_ticket57.py`（11 条，全部打**真实 PG**）：本机 PG 账号 `rolcreatedb=false`，建不了独立测试库，改用 **session temp table 遮蔽同名 public 表**（PG 把 `pg_temp` 恒置于 `search_path` 之首，`ON COMMIT PRESERVE ROWS` 活过事务边界，会话结束自动消失）——生产表一行不动，而 `int(cur.rowcount)`、`NOT (symbol = ANY(%s))`、jsonb 回填列的保留都是真执行。无 PG 时整组 `skip`（票面记录写的是本机实测通过数，skip 不算通过）。
  (a) `test_republish_drops_symbols_that_left_the_board`；(b) `test_empty_board_clears_the_day_instead_of_keeping_the_old_one`；(c) `test_replaying_the_same_board_deletes_nothing`（附带断言 `created_at` 不被重写）；(d) `test_transaction_failure_leaves_the_previous_board`；(e) `test_write_after_read_mismatch_names_the_intruder`（替身连接回读多塞 `301606.SZ`，断言异常信息点名它）。
  另加 6 条：`test_republish_also_cleans_a_pre_existing_ghost`（库里本来就有的幽灵，一次正常重发即消失）、`test_surviving_rows_keep_the_backfilled_hit_columns`（仍在榜的行上 `entry_*`/`hit_summary` 不被清）、`test_signals_of_another_trade_date_are_rejected`、`test_duplicate_symbol_in_board_is_rejected`、`test_freshness_flags_board_wider_than_the_published_one`、`test_freshness_passes_when_stored_matches_published`。
- [x] **新鲜度门禁升级为集合级**：`quant/pipeline/freshness.py:check_signals`（`264-321`）先无条件把全部 `strategy_id` 解析成名字，再与当日 publish 的 `published` 计数逐个比对（`301-306`），`counts[sid] > published[name]` 的进 `ghosts`，`ok = not missing and not unavailable and not ghosts`（`321`），detail 追加「N 个配置的库内榜单多于当日 publish 记录（旧行未清）：…」（`307-312`）。沿用主链路 detail 计数，没新增表。
- [x] **票 56 收尾联动**：见下方「落地实测」。

## 落地实测（2026-11-03，真实库 `quant`）

**只读体检 → 清账 → 复检**（三段输出全部原样存证）：

| 阶段 | 命令 | 结果 | 存证 |
|---|---|---|---|
| 清账前 | `python -m scripts.audit_signal_ghosts` | 可疑分区 1 个、其中可证多写 1 个：`2026-10-30 多因子综合v1#14：库里 31 行｜2 个写入时刻｜sum(weight)=1.033323｜等权 0.033333｜publish 30 条` ⇒ 退出码 1 | `logs/signal_ghosts_before.txt` |
| 清账 | 同上 `--apply --date 2026-10-30` | `多因子综合v1#14：榜 30 条｜清掉不在新榜的旧行 1 行`；复检仍报该分区，但已是 `库里 30 行｜sum(weight)=0.999990` | `logs/signal_ghosts_apply.txt` |
| 清账后 | 同第一条 | `多次写入的分区 1 个，其中需要处理 0 个`，判定改为「行数与 publish 记录一致（多次写入但榜没变宽）」 ⇒ 退出码 0 | `logs/signal_ghosts_after.txt` |

票面基线兑现：`#14` 从 **31 行 / sum 1.033323** 变成 **30 行 / sum 0.999990**，幽灵 `301606.SZ` 消失；其余 7 个配置 `insert_runs=1`，一行未动（体检脚本从头到尾只报出这一个分区）。

清账后集合级新鲜度门禁放行：`python -m scripts.check_freshness --date 2026-10-30` ⇒ 退出码 0，`signals` 项 `ok: true｜"7 个策略当日有榜单"`（`quant/pipeline/freshness.py:264-325` 只遍历 active 策略；没触发「旧行未清」分支，说明 7 个 active 配置的库内榜长都不大于当日 publish 记录）——存证 `logs/freshness_after57.txt`。

**全量回归**：`.venv/bin/python -m pytest -q` ⇒ **955 passed, 25 warnings in 146.80s**（票 56 收尾时 944 + 本票新增 11）。签名从 `save_signals(conn, strategy_id, signals)` 变成带 `trade_date` 的四参后，需要同步改的调用点全部改了：`quant/pipeline/backend.py:396-407`（`publish()` 用 `write.inserted` 记账，`write.deleted > 0` 时在 detail 里落 `dropped` + `dropped_reason`，让「这次重发清掉了旧行」在 `pipeline_run` 里留痕）、`scripts/backfill_confirm.py:137`、`tests/test_ticket18.py`（原来断言返回 `int`，现改断言 `(inserted, deleted)` 且必须有一条 `DELETE FROM strategy_signal` 调用、其参数里的符号集合等于本次榜；替身还要给 `cursor.rowcount`，否则写后回读门禁在 mock 上必炸）、`tests/test_ticket52.py`（`_stub_publish` 返回 `BoardWrite`）。

**重跑发布**（票 56 收尾联动，本票落地的唯一合法执行路径）：`python -m scripts.run_pipeline --date 2026-10-30 --skip-hit-tracking`，21:22:57 → 21:46:14（23 分 17 秒），`pipeline_run` 状态 **done**（run 5 那条记录被同键覆盖，覆盖前的原状已存 `logs/pipeline_run_1030_before57.json`）。逐步骤：ingest 21:22:57→21:40:18（`failures {}`）、cross_check →21:40:21、adjust →21:40:21、factors →21:43:48（重算 18 个交易日、1,167,101 行）、signals →21:45:35（**173 条 / 7 个策略 / failures {}**）、publish →21:45:35、confirm →21:46:14、hit_tracking `skipped`、delivery 快照 `data/snapshots/signals/2026-10-30.parquet`（7 个策略）。

publish 明细与库内实测（`SELECT count(*), sum(weight) … GROUP BY strategy_id`，存证 `logs/after57_republish_checks.txt`）：

| 配置 | 本次发布 | 库里行数 | `sum(weight)` | 写入时刻桶 |
|---|---|---|---|---|
| #2 M3演示策略 | 30 | 30 | 0.999990 | 1 |
| #14 多因子综合v1 | 30 | 30 | 0.999990 | 2（29 行 `11-02 20:06` + 1 行 `11-03 16:24`） |
| #15 价值低估值v1 | 30 | 30 | 0.999990 | 1 |
| #16 动量反转v1 | 30 | 30 | 0.999990 | 1 |
| #17 龙头战法 | 15 | 15 | 1.000005 | 1 |
| #21 RPS 动量突破 | 20 | 20 | 1.000000 | 1 |
| **#25 机构抱团** | **18** | **18** | 1.000008 | 2（8 行 `11-03 16:24` + 10 行 `11-03 21:40`） |
| 合计（active） | **173** | **173** | — | — |

`机构抱团` 8 → 18 兑现，且与票 56 的只读复算（`logs/funnel_after56.txt`，7 个 active 配置 173 条）**逐位对上**——只读复算与真实落库第一次一致。库里另有 `#24 涨停洗盘`（draft，1 行，`sum=0.1`）不在本次发布范围，属票 35 的历史遗留，未动。

`publish` 步骤 detail 的 `dropped` 是 `null`：7 个配置本次 `deleted` 全为 0——#14 的幽灵已在前面用 `--apply` 清掉，#25 的新榜是旧榜的超集（8 只全在，另加 10 只）。这说明「整集替换」在正常增量场景下**不会误删**，也说明 detail 里的 `dropped` 只在真的掉人时出现，不是恒有字段。

复检全部干净：`scripts/audit_signal_ghosts` 只读 ⇒ `多次写入的分区 2 个，其中需要处理 0 个`（两个分区都判「行数与 publish 记录一致」）退出码 0；`scripts/check_freshness --date 2026-10-30` ⇒ `status ok`、`signals` 项 `7 个策略当日有榜单` 退出码 0。存证 `logs/signal_ghosts_after_republish.txt`、`logs/freshness_after_republish.txt`。

## 落地中改掉的两个自身缺陷（如实记录）

1. **退出码过度报告**（加 `verdict`/`needs_attention` 之前）：`--apply` 清账后分区仍因存在 2 个 `created_at` 桶被判「可疑」，即使库里 30 == publish 30 ⇒ 脚本对干净库返回非零。改为三档判定，并把「拿不到 publish 记录」单列为`无法证伪`（仍算需要处理，未验证 ≠ 通过）。
2. **等权启发式推翻精确比对**（重跑发布当场暴露）：`#25` 库里 18 行、publish 18 条，完全一致，却因 `18 × 0.055556 = 1.000008 > 1 + 1e-6` 被报成「可证多写」⇒ 干净库又非零退出。根因是两条判据并联且启发式优先。现在**有 publish 记录时只按行数比**，等权启发式仅在没有 publish 记录时使用，且容差按 `行数 × 1e-6` 放大（权重存到 6 位小数，舍入误差逐行累加，31 行等权榜的合法上偏就有 3.1e-5）。`tests/test_ticket57.py` 补 3 条纯逻辑用例钉住：`test_publish_record_outvotes_the_equal_weight_heuristic`、`test_equal_weight_heuristic_only_when_no_publish_record`、`test_missing_publish_record_is_not_a_pass`。全量回归随之从 955 变为 **958 passed**。

本次重跑**跳过了 hit_tracking**（`--skip-hit-tracking`，步骤状态 `ok` + `detail.skipped: true`）：榜单集合正确后，票 22 的事后回填口径不受影响，但库里 `entry_date`/`hit_summary` 仍是旧运行留下的（实测 #14/#25 的 `entry_date IS NOT NULL` 行数都是 0——这两天的榜本来还没回填过）。回填属票 22/36 的调度范围，不在本票。

**`created_at` 语义的一个更正**：本票把它当「发布时刻」的法医证据，实测它其实是**写入事务的开始时刻**（`now()` 的行为）——run 6 的 publish 步骤时间戳是 21:45:35，而它写下的 10 行 `created_at` 是 21:40（该事务起于 factors 步骤之前）。这不影响本票的判定（同一事务内的写入共享一个桶，跨次发布必然不同桶，正是 `count(DISTINCT created_at) > 1` 想要的），但票面「插入时刻分成 2 次运行」的措辞应按「写入事务时刻」理解，`#14` 的 `11-03 16:24` 与 run 5 publish 的 `16:31:15` 不是矛盾。

## 范围边界

不改 `weight` 的生成定义（优化器给权重属票 18/40 的仓位语义，`quant/strategy/engine.py:300-325`）；不给 `strategy_signal` 加发布批次/版本列（若要做，属票 15 血缘范畴，本票先用 `created_at` 法医 + 集合替换把正确性钉住）；不动 `hit_tracking` 的回填算法（它只是受害者）；不改报告/确认的展示逻辑（榜单集合正确后它们自然正确）。
