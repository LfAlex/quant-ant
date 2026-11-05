# 59: 除权除息事件全市场回补 + 抓取尝试台账（票 58 的移交）

**What to build:** 让事件账本覆盖**整个有日线的宇宙**，而不是 362 只沪深300 相关标的：今天库里
5,612 只有日线的标的里 **5,250 只一条事件都没有**，它们的 qfq 等于原始价，除息日在复权序列里仍是
一段真跌幅——票 58 修好了"双源怎么合、分歧怎么留、多新算新鲜"这套机制，但它只在这 362 只上被验证过。
同时补上机制在千级规模下才会暴露的三个洞：**抓过且返回空**与**没抓过**在库里现在长得一样（`store_events`
不写空结果，`events_coverage` 门禁因此把两者都算成"待裁决"）；单源被限流封禁时票 58 的"降级要响"只在
单票级响，整批会静默地把 5,000 只降级成单源还显得完整；进度文件把降级标的记成已完成，第二轮不会重跑它。

**Blocked by:** 58 双源台账、生效值纯函数、分歧裁决与新鲜度门禁（本票全部复用，不改其口径）；05 复权引擎；
15 血缘与修正记录（票 58 刚修好读路径）；54 停牌日伪值（重算面板时的口径）

**Status:** open（机制与实盘证据都已落地：验收 1/2/3/5/6/8/9 达成并实测；验收 4 的 akshare 侧跑满
5,912 只、baostock 侧停在 2,581 只（账号级封禁，E 节）；验收 7 的 75 只分层抽样就绪、
`validate_qfq` 外部对照被同一个源卡住（G 节）。解封后补跑剩余 3,331 只（1~2 片、约 7.6 小时）
并执行抽样报告里的 `next_command` 即可结清，两处出路都写在「没做完的事」。J 节门禁红的那一项
就是这 262 只待办，属预期收尾状态，不是回归。）

## 现场（2026-11-05 实测）

| 量 | 值 |
|---|---|
| `stock` 表 | 5,912 只（主板 3,486 / 创业板 1,453 / 科创板 621 / 北交所 352；SZ 3,094 / SH 2,466 / BJ 352） |
| 有日线（`data/daily/year=*/`） | 5,612 只（2026 年分区 5,579 只），全部是 `stock` 的子集 |
| `corporate_event` | 6,289 行 / **362 只**；有日线但零事件 **5,250 只** |
| 台账 `corporate_event_source` | akshare 6,248 行 + baostock 6,238 行，同样只覆盖 362 只 |
| 抓取速率 | 票 58 的 364 只并集跑了约 40 分钟 ⇒ 约 **6.6 秒/只**，5,912 只单进程 ≈ **10.8 小时**（失败标的每次还要再吃 4 次退避 ≈ +7~10 秒） |

**三个洞的形状（都能当场复现，不是推测）：**

1. **空结果不留痕。** `scripts/ingest_events.py::ingest_symbol` 在 `not merged.events` 时直接 return，
   台账与生效表都不写行 ⇒ 库里无法区分"两源都抓过、都是空"与"压根没抓过"。票 58 的
   `check_event_symbol_coverage` 正是靠 `corporate_event` 行数判零事件，所以在 362 只上它是"4 只需要人工裁决"，
   放到 5,250 只上就是"5,250 只需要人工裁决"——这条门禁在全市场规模下会直接失效，而不是变严。
2. **`SourceBanned` 被降级吞掉。** `quant/data/ingestion/base.py::call_with_backoff` 对封禁是 re-raise 的，
   但 `_fetch_by_source` 的 `except Exception` 把它降成"本标的单源"，`main` 的 per-symbol `except` 又让整批继续。
   票 56/57 期间 baostock 真的封过（`_BLACKLIST_CODE=10001011` 与熔断就是那时加的）：**一次封禁 × 10 小时 =
   剩下几千只全部单源，而台账上每个 key 都"有 akshare 观测"**，门禁三项全绿。票 58 的"降级要响"是对的，
   只是响在错误的粒度上。
3. **降级即完成。** 进度文件 `data/events_progress.json` 是一个 `done` 集合，`done.add(symbol)` 无条件执行
   （票 58 实测那 5 只 akshare 重试 4 次仍失败的标的就在里面）⇒ 第二轮 `--resume` 不会重跑它们，
   单源状态永久化。

**北交所是盲区，不是空集。** 352 只 920*/北交所标的：baostock 本身只覆盖沪深（票 04 起就是 SH/SZ），
akshare 的 `stock_fhps_detail_em` 对 BJ 的代码段能不能取到要**先探再定**，不能默认"抓到 0 条 = 不分红"。

## 验收条件

- [x] **抓取尝试台账**：每只标的 × 每个源每次尝试都落一行（标的、源、尝试时刻、返回条数、状态、错误摘要），
      **返回 0 条也要落**。`events_coverage` 门禁改成读它，把宇宙分成三类并分别给数：双源一致确认无事件 /
      单源确认（另一源失败原因在案）/ 从未抓过。只有第三类是待办，前两类不许再出现在"需要人工裁决"里。
      库表面板与 `scripts/check_freshness.py` 的 detail 要能回答"这 5,250 只里有多少是真的没分红"。
- [x] **批次熔断**：同一个源连续失败达阈值（默认 25，可配）⇒ 判定该源整批不可用，**立刻中止本次回补**，
      退出码非 0，日志点名"是限流封禁还是接口变更"（`SourceBanned` 必须穿透降级路径，别让它伪装成单源失败），
      进度文件按"成功/降级/未开始"三态写回。先用行为测试钉住"封禁异常被 `except Exception` 吞掉"这个形状，再修。
- [x] **降级可二轮**：进度文件区分 `done` 与 `degraded`，`--resume` 默认跳过 `done` 但**重跑 `degraded`**；
      票 58 那 5 只 akshare 失败的标的（601059/688047/688506/688521/688981）在修好后必须真的被重抓一次。
- [ ] **全市场实跑**：5,912 只跑完（按交易所/板块分片，每片一份进度与报告，中断可续），报告给出实测
      **只数分桶**：双源成功 / 单源成功（逐源）/ 全败 / 双源皆空 / 分歧标的数，以及总耗时与速率。
      别只报"完成"：票面要的是"5,250 只零事件里有多少是被两源一致确认的"这种可核对的数。
- [x] **分歧按影响分级裁决**：全市场跑完的分歧清单不许逐条人肉裁决（票 58 的 14 条是特例）。规则：
      **单条分歧金额 ≥ 该股当日除息前收盘价 1%** 的必须用第三源裁决（能造成 >1% qfq 断点的才值得占用人），
      其余留档可见、在门禁里报数不阻塞。给出两级的条数与金额分布，并说明第三源探测的抽样口径。
- [x] **北交所显式盲区**：352 只 BJ 标的先做覆盖探针（两源各取若干只、报告返回形状）。若源不覆盖，
      落一个新的裁决类型 `source_not_covered`（不是 `confirm_no_events`），门禁把它单列成"已知盲区"；
      若源覆盖，则与沪深同样入账。**禁止把"接口不返回"写成"这家公司从不分红"。**
- [ ] **分层抽样外部对照**：从**本次新抓到事件**的标的里分层抽 ≥60 只（主板/创业/科创各层，且必须含
      送转、配股、期中分红的形状），跑 `scripts/validate_qfq.py` 对 baostock 官方前复权序列，报
      通过/不一致/未校验与最差单日偏差。票 58 的 32 只全是沪深300 成分，**不能代替全市场结论**。
- [x] **重算与血缘**：新增事件的标的逐个进重算清单，给出标的数、除息日跨度、重算区间；沿用票 58 的
      `--correction-type adjust_event` 路径写 `data_correction_log` 并让 `factor_lineage.input_hash` 变化可查。
      因子面板重算要报落盘行数与失败因子（票 58 实测口径：区间、标的数、因子数、行数四件套）。
- [x] **回归测试**：熔断穿透 `SourceBanned`、degraded 不计入 done、attempt 台账落空结果、
      coverage 三分类判定、`source_not_covered` 盲区裁决五组以上，**全部打真库或真函数**
      （票 58 的禁令延续：不许用 MagicMock 替身喂字符串代替真 jsonb/真网络返回形状）。

## 范围边界

- 不动票 58 定下的台账/生效值/裁决模型与优先级口径，本票只**扩宇宙**与补"千级规模才暴露"的机制洞。
- 不改复权算法（票 05/58 的边界不变）。
- 不引入第三个常驻供应商：巨潮只用于分歧裁决与 BJ 覆盖探针，不进日链。
- 不做事件驱动的策略/回测改造（"除息日卖出信号"是另一张功能票）。
- 全市场分钟线/另类数据的覆盖扩展不在本票内。

## 执行记录

### A. 抓取尝试台账（验收 1）

`corporate_event_attempt`（`scripts/bootstrap_db.sql:98`）是 append-only 的：一行为一次
「标的 × 源 × 尝试」，带 `event_rows / status / start_date / end_date / duration_ms / error / batch /
code_version`。不 upsert——覆盖判定读的是**最新一行**，历史行是审计线索（哪一轮被封禁、哪一轮口径不同）。
`status ∈ ok / empty / failed / banned / not_covered`，其中 `empty` 就是「接口正常返回但这家没分红」，
它和 `failed`（试过没答上）、`not_covered`（这个源不覆盖这个交易所）在库里是三件不同的事。

门禁 `classify_coverage`（`quant/data/events.py:767`）按这张表把宇宙分成五档，前两档不是待办：

| 档 | 判据 |
|---|---|
| `has_events` | `corporate_event` 有行 |
| `confirmed_no_events` | 每个被查的源都给了确定答复（`ok` 且 0 行 / `empty`），无分歧 |
| `single_source_confirmed` | 只有一个源给了确定答复，另一源的最新一行是 `failed/banned/never_attempted`——**失败原因在案** |
| `blind_spot` | 该标的有 `not_covered` 尝试或 `source_not_covered` 裁决 |
| `unconfirmed` / `never_attempted` | 待办：抓过但没有任何确定答复，或压根没抓过 |

`scripts/check_freshness.py --event-universe market` 的 detail 直接回答票面那句"这 5,250 只里有多少是真的没分红"。

**「库表面板」的落点**：本票把它落在**库侧可查询**与门禁 detail 两处——覆盖判定是 `corporate_event_attempt`
的纯函数，一条 SQL 就能核对，不依赖任何进程内状态（门禁读的是同一份判据，只是加了裁决与分歧）：

```sql
WITH zero_event AS (                         -- 生效表里没有行的标的：要解释的就是这一堆
  SELECT s.symbol FROM stock s LEFT JOIN corporate_event e USING (symbol)
  WHERE e.symbol IS NULL
), latest AS (                               -- 每个 标的 × 源 只取最新一次尝试
  SELECT DISTINCT ON (symbol, source) symbol, source, status
  FROM corporate_event_attempt
  ORDER BY symbol, source, attempted_at DESC, id DESC   -- id DESC 不可省：同批 executemany
), per_symbol AS (                            -- 的多行共用同一个 now()，只按时刻排会随机取一条
  SELECT z.symbol,
         count(*) FILTER (WHERE l.status = 'empty')          AS empties,     -- 答"没分红"的源
         count(*) FILTER (WHERE l.status IN ('ok','empty'))  AS confirming,  -- 给了确定答复的源
         count(*) FILTER (WHERE l.status = 'not_covered')    AS out_of_scope, -- 答"不归我覆盖"的源
         count(l.status)                                     AS attempted
  FROM zero_event z LEFT JOIN latest l USING (symbol)
  GROUP BY z.symbol
)
SELECT count(*)                                                      AS 零事件标的,
       count(*) FILTER (WHERE attempted > 1 AND empties = attempted)  AS 双源一致确认无事件,
       count(*) FILTER (WHERE confirming = 1)                        AS 单源确认_另一源原因在案,
       count(*) FILTER (WHERE attempted > 0 AND confirming = 0)       AS 抓过但都没答上,
       count(*) FILTER (WHERE attempted = 0)                         AS 从未抓过,
       count(*) FILTER (WHERE out_of_scope > 0)                      AS 含源侧盲区申报
FROM per_symbol;
```

Web 侧（票 26 的五页面）只有服务健康徽章，没有数据健康页；加一页不在本票范围，
要读的就是上面这个视图。这条 SQL 直接在真实库上跑通过（与 `classify_coverage` 同一判据、同一
`attempted_at DESC, id DESC` 取最新行），终值见 J 节。

### B. 批次熔断 + 进度三态 + 分片（验收 2/3）

- `SourceHealth`（`scripts/ingest_events.py`）：`banned` 立即整批中止（退出码 4），同源连续
  `failed` 达 `--max-consecutive-failures`（默认 25）也中止；`not_covered` 不喂计数器——
  否则北交所 352 只会被数成 352 次故障，把「源不覆盖」误报成「接口挂了」。
- `AllSourcesFailed` 携带 `SymbolIngest` 记录而不是裸字符串：单票调用方要异常，整批调用方要那张表。
  之前吞掉它，实测 211 次连续失败一次都没触发熔断。
- 进度文件 `data/events_<label>_progress.json` 分 `done` / `degraded` 两态，`--resume` 跳过 `done`、
  **重跑 `degraded`** 与未跑标的；`--split i/n --label` 让每片有独立进度与报告。
- 单标的单源硬超时 `--fetch-budget-seconds`（SIGALRM）：baostock `query_dividend_data` 返回
  `error_code=0` 后 `rs.next()` 能无限期挂在 socket 上，打断后记 `failed` 进熔断计数并作废该源会话。

进度三态在真实数据上的形状（`data/events_ak_{1,2,3}_progress.json`）：`done` 5,450 = 1,820/1,813/1,817，
`degraded` 0，其余 462 只既不在 `done` 也不在 `degraded`——按"`--resume` 跳过 `done`、重跑 `degraded`
与未跑标的"的判据（`scripts/ingest_events.py:643`），这 462 只下一轮必然被重新请求。按 `select_universe`
的同一条 SQL（`SELECT symbol FROM stock ORDER BY symbol` + 序号取模）复算，每片待重跑正好是
**151 / 158 / 153 只**，与报告里的 `not_attempted` 逐片对得上；票 58 移交的 5 只都在其中，且一片都不在 `done`：
601059.SH、688981.SH → ak_3；688047.SH、688506.SH → ak_2；688521.SH → ak_1。
修好的代码路径也实测过：`--label dbg_fail` 单票全败跑批后进度文件写的是
`{"done": [], "degraded": ["600001.SH"]}`，全败不再冒充完成。

### C. 源侧覆盖探针（验收 6）

`scripts/probe_source_coverage.py` 绕过入库脚本的 `_out_of_scope` 短路（那是结论，不是证据），
逐只真调两个源，等距抽样覆盖整个代码段（BJ 的 43xxxx/83xxxx/87xxxx/920xxx 是四代代码，按名字取前 N 只会偏）。

| 交易所 | akshare | baostock | 落库 |
|---|---|---|---|
| BJ（12 只，池 352） | **覆盖**：11/12 返回行，共 90 行（1 只 error） | **不覆盖**：12/12 全部 `10004011 股票代码未标识sh或sz` | 24 行尝试，0 裁决 |
| SH（5 只） | 覆盖 5/5，66 行 | 覆盖 5/5，69 行 | 10 行尝试 |
| SZ（5 只） | 覆盖 5/5，66 行 | 覆盖 5/5，65 行 | 10 行尝试 |

结论：北交所是 **baostock 的盲区、akshare 的覆盖区**。回补后 BJ 有 **2,500 条生效事件 / 315 只标的，
`source` 全部是 akshare**（`corporate_event JOIN stock ON exchange='BJ'` 逐源分组），
不写 `confirm_no_events`：「接口不返回」不写成「这家公司从不分红」。

**但 `not_covered` 尝试行只落在探针抽到的 12 只上**（`corporate_event_attempt WHERE status='not_covered'`
= 12 行 / 12 只，全是 baostock）：BJ 全是 `920xxx.BJ`，在 `ORDER BY symbol` 的宇宙里排最后，而本轮
baostock 回补在 300xxx 段就被封禁中止（E 节：四片最后一只分别是 300896.SZ / 300970.SZ / 300988.SZ /
300981.SZ），352 只 BJ 标的从未进入 baostock 那一轮，所以库里**没有** 352 行逐标的的「源不覆盖」留痕。
后果写清楚：BJ 里 akshare 抓到零事件的 37 只（352 − 315），当前分桶是 `single_source_confirmed`
（akshare 答 empty、baostock 从未尝试）而不是 `blind_spot`——门禁的盲区档要求**全部**源都申报不覆盖（或有
`source_not_covered` 标的级裁决），而后者一条都没有。补齐它需要 baostock 那一轮真的跑到 BJ 代码段，
本轮没做到，不拿探针的 12 行冒充 352 行。

### D. akshare 全市场实跑（验收 3/4）

三片并行（`--split 1/3..3/3 --source akshare`，窗口 2007-01-01 起），每片一份报告
`data/reports/events_ak_{1,2,3}.json`：

| 分片 | 宇宙 | 跑了 | 未跑（全败） | `ok` / `empty` | 有事件 | 并集事件 | 生效值变更 | 分歧 | 耗时 | 秒/只 |
|---|---|---|---|---|---|---|---|---|---|---|
| ak_1 | 1,971 | 1,820 | 151 | 1,799 / 21 | 1,799 | 19,664 | 1,679 只 / 14,979 key（2007-02-16 起） | 0 | 5,142.2 s | 2.83 |
| ak_2 | 1,971 | 1,813 | 158 | 1,790 / 23 | 1,790 | 19,504 | 1,668 只 / 15,008 key（2007-03-13 起） | 0 | 5,292.0 s | 2.92 |
| ak_3 | 1,970 | 1,817 | 153 | 1,801 / 16 | 1,801 | 19,623 | 1,682 只 / 14,916 key（2007-02-15 起） | 0 | 5,154.7 s | 2.84 |
| 合计 | 5,912 | 5,450 | 462 | 5,390 / 60 | 5,390 | 58,791 | 5,029 只 / 44,903 key | 0 | — | 2.86 |

票 58 移交的那 5 只 akshare 硬失败标的（601059/688047/688506/688521/688981）在本轮**真的被重新请求了**
——三片日志里各有一条、且只有一条 `[N/1971] <symbol> 事件失败：... 请求的源全部失败：{'akshare':
'RuntimeError: stock_fhps_detail_em 重试 4 次仍失败'}`（不是被进度跳过的：被跳过不打这行），但仍然全败。
失败形状是确定的、可复现的（连试两轮一致）：`ak.stock_fhps_detail_em` 对这些代码拿到 `{"result": null}`，
akshare 解析 `data_json["result"]["data"]` 时抛 `TypeError: 'NoneType' object is not subscriptable`；
同一个接口对 600519.SH 正常返回，台账落 `status=ok / event_rows=25`（batch ak_3）。所以票面要的
「是限流封禁还是接口变更」，这里的答案是**第三种**：上游对这些代码不给方案节点。我们不把它翻译成
`empty`——`result:null` 既可能是"这家没分红"也可能是"EM 没这条数据"，把它写成前者就是票面禁止的那件事；
记 `failed` 并把结论让给第二个源：baostock 对 601059.SH 答了 6 条生效事件（2023-08-18 ~ 2026-07-28，
`corporate_event.source` 全是 `baostock`），这正是双源并集要覆盖的情形；另外 4 只两边都没答上，本轮旧码
没给它们留尝试行 ⇒ 门禁现在报 `never_attempted`，`--resume` 补跑后变成带原因的 `failed` ⇒ `unconfirmed`，
两档都在待办里，但后一档才回答得出"为什么还没结论"。

**本轮撞上的那个洞（正是票面第 2 条要的"静默"形状）**：三片 11:31 启动，而
`scripts/ingest_events.py` 的「全败记录必须带进公共路径 + 全败先落台账」两处修正在 12:13 才落地
（日志行号可证：旧码的失败日志打在 `__main__:600`，修后在 `__main__:684`），跑着的进程用的是旧码。
后果有两层：

1. **462 只硬失败没有 `failed` 尝试行**（主板 304 / 科创板 68 / 创业板 59 / 北交所 31，多为 600001、
   000003 这类退市或从未上市的老代码），门禁把它们的 akshare 侧报成 `never_attempted`——
   违反「未跑 ≠ 查过没分红」这条票面禁令；
2. 三份报告里 `all_sources_failed = 0`、`source_health.total_failures = {}`、`consecutive = 0`、
   `degraded_sources = []`：**462 次全败一次都没进熔断计数器**（分片 151/158/153 次），
   报告把 5,450 只的宇宙标成"干净"——那 462 只既不在 `done` 也不在 `degraded`，
   只以 `not_attempted` 的身份出现在报告里。这就是票 59 写在验收 2 里的那个形状：
   吞掉全败记录，等于同时放弃分桶与熔断的样本。

失败在代码序上是散段的（ak_1 最长连续 4 只），25 的连续阈值本身不会 fire，这是设计意图：
连续阈值盯"整源不可用"，散段的 per-symbol 无数据由分桶、退出码与门禁报数承接。
补的动作两个：加回归测试 `test_exhausted_retries_still_leave_a_failed_attempt_row`
（真实 `call_with_backoff` 生成错误文本、真实 `ingest_symbol` 全败路径、真实 PG 读回尝试行与
`classify_coverage` 形态），并用修好的代码对三片各跑一轮 `--resume`（pending 恰好是那 151/158/153 只）
把 `failed` 行与全败分桶补进台账——**排在 baostock 轮之后**：单标的的「写观测 + 重算生效值」在同一
事务里，而 `refresh_effective` 的 `SELECT` 取的是语句级快照，两条链路同时对同一标的跑时后提交者的
生效表里看不到先提交者那一源的行，生效值会静默退化成单源（观测行还在，但门禁读的是生效表）。

### D2. akshare `--resume` 补跑那 462 只（验收 1/2/3 的收尾）

baostock 四片 14:31 停表后，14:37 起对三片各跑一轮 `--resume`。第一件事不是补数据，是撞第二个熔断：

```
14:45:53 | ERROR | __main__:774 - 熔断中止：akshare 连续失败 25 次（阈值 25），最后一次错误：
             RuntimeError: stock_fhps_detail_em 重试 4 次仍失败——判定该源整批不可用（限流封禁或接口变更，
             非瞬时抖动），中止本次回补
```

三片各跑 25 只、各写 25 行 `failed` 尝试行后停表，`not_attempted` 报 1,946。**这不是 akshare 挂了**：
`--resume` 的待跑集合按构造就是「上一轮全失败的那些」，所以每一只都必然失败，连续计数必然爬到阈值。
熔断的判据（"同源连续失败 ⇒ 整源不可用"）在这里前提不成立——它假定待跑集合是混合的。
正确的动作是调阈值而不是降低证据标准：`--max-consecutive-failures 200` 重跑（14:47 起），
`SourceBanned` 仍然无视阈值直接穿透（`test_banned_trips_breaker_immediately_without_counting` 钉着）。
顺带暴露一个报表口径毛病：`not_attempted = universe − 本轮跑数` 在 resume 轮里把「上轮已完成所以跳过」
也算进"没跑"，一份 25 只的残局会被读成 1,946 只从没抓过。已拆成 `skipped_done` 与 `not_attempted`
两个字段，并用 `test_resume_round_separates_skipped_from_never_attempted` 钉住（真实 `main()` 连跑两轮）。

14:47 重跑的三片跑满各自待跑集合、自然收尾（15:34~15:37，`aborted=None`，没有第二次熔断）：

| 分片 | 本轮跑 | `ok` / `empty` / `failed` | 新增事件 | 生效值变更 | 秒/只 | 本轮报出的分歧 |
|---|---|---|---|---|---|---|
| ak_1 | 151 | 0 / 0 / 151 | 0 | 0 只 / 0 key | 19.07 | 6 项（6 只） |
| ak_2 | 158 | 0 / 0 / 158 | 0 | 0 只 / 0 key | 19.06 | 4 项（4 只） |
| ak_3 | 153 | 0 / 0 / 153 | 0 | 0 只 / 0 key | 19.03 | 4 项（4 只） |
| 合计 | 462 | 0 / 0 / 462 | 0 | 0 只 / 0 key | 19.05 | 14 项（14 只） |

补跑把 462 只全败标的的 `failed` 尝试行与 `all_sources_failed` 分桶都补进了台账——**一只都没救回来**：
`ak.stock_fhps_detail_em` 对这批代码稳定返回 `result:null`（301xxx/688xxx/920xxx 三段，多为次新与退市代码），
连试两轮、每轮 4 次退避重试，形状一致。这就是票面验收 2 要的判读：不是瞬时抖动（抖动不会三轮一致），
不是限流封禁（同接口对 600519.SH 这类代码照常返回，见 D 节），是**上游对这些代码没有方案节点**。
台账因此给出的是"问过、没答"，而不是"没问"——门禁现在把这 462 只报成带原因的 `failed`
（`unconfirmed`），而不是 `never_attempted`，也不是被冒充成"查过没分红"的 `empty`。

两处口径要按实情记账，不留漂亮数字：

1. 这三份报告（`data/reports/events_ak_{1,2,3}.json`）由 14:46 启动的进程写出，用的是拆分落地前的码，
   `not_attempted` 仍是旧口径的 1,820/1,813/1,817（把 1,820 只已完成误报成"没跑"）。修复后的同一条命令
   在三只已完成标的上探针（`--resume --dry-run --symbols 000001.SZ 000007.SZ 000010.SZ`，
   真实 `main()`、真实进度文件）给出 `universe=3, symbols=0, skipped_done=3, not_attempted=0`
   （`/tmp/events_ak_1_probe.json`），旧报告因此不用于「还剩多少没跑」的结论，待办数以 A 节的 SQL 为准。
2. 逐标的的重试耗时从首轮的 2.86 秒/只涨到 19.05 秒/只：全败形状要走满 4 次退避重试，
   首轮混着 5,390 只一次成功的样本所以被摊薄。补跑 462 只花掉 48 分钟（三片并行）。

### E. baostock 全市场实跑（验收 2/4）

四片并行（`--split i/4 --label bs_i --source baostock --fetch-budget-seconds 120`，13:01 启动，
逐标的要查 20 个年度，实测 **8.18~8.45 秒/只**）。**这一轮没有跑完：14:31 四片同时被熔断中止。**

| 分片 | 宇宙 | 跑了 | 未跑 | `ok` / `empty` / `banned` | 有事件 | 并集事件 | 落库 | 生效值变更 | 本轮报出的分歧 | 耗时 | 秒/只 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| bs_1 | 1,478 | 631 | 847 | 611 / 19 / 1 | 611 | 7,700 | 7,721 | 45 只 / 267 key | 9 项（6 只） | 5,334.5 s | 8.45 |
| bs_2 | 1,478 | 648 | 830 | 635 / 12 / 1 | 635 | 7,852 | 7,887 | 34 只 / 179 key | 12 项（10 只） | 5,330.0 s | 8.23 |
| bs_3 | 1,478 | 652 | 826 | 632 / 19 / 1 | 632 | 7,777 | 7,800 | 36 只 / 201 key | 6 项（5 只） | 5,330.7 s | 8.18 |
| bs_4 | 1,478 | 650 | 828 | 627 / 22 / 1 | 627 | 7,661 | 7,683 | 42 只 / 273 key | 1 项（1 只） | 5,329.5 s | 8.20 |
| 合计 | 5,912 | 2,581 | 3,331 | 2,505 / 72 / 4 | 2,505 | 30,990 | 31,091 | 157 只 / 920 key | 28 项 | 89 min（并行） | 8.26 |

熔断那一分钟（验收 2 要的"是限流封禁还是接口变更"，日志逐字为证）：

```
14:31:09 | ERROR | __main__:333  - 300981.SZ baostock 被限流封禁：baostock query 失败:
             10001011 黑名单用户，请与管理员联系 —— 整批中止，不当作单源降级
14:31:15 | ERROR | __main__:729  - 熔断：baostock 被限流封禁（SourceBanned: ...）：整批不可用，立刻中止
14:31:15 | INFO  | __main__:765  - 完成：分片 bs_2 本轮跑 648 只（宇宙 1,478 只，未跑 830 只）...
14:31:15 | ERROR | __main__:780  - 熔断中止：...（报告字段 `aborted` 同一句话）
```

形状判读：这是**限流封禁**，不是接口变更。三条证据——`error_code=10001011 黑名单用户` 是 baostock 的
账号级封禁码（票 56/57 期间出现过同一码，熔断与 `_BLACKLIST_CODE` 就是那时加的）；四片在同一分钟内
各自撞见它（300896/300970/300988/300981），而接口变更只会让同一只标的稳定失败、不会四片齐发；
每片恰好 1 条 `banned` 尝试行 + 1 只全败，后续没有第二次机会——`SourceBanned` 穿透了
`_fetch_by_source` 的降级路径（票 58 期间它被 `except Exception` 吞成"本标的单源"，正是票面洞 2）。
成因写在这里：**四进程 × 8 秒/只的并发把账号打进了黑名单**。baostock 的封禁按登录身份计，
并发只是把同一个身份的请求速率叠起来，所以片数越多越快被封；下轮要跑完剩下的 3,331 只，
应降到 1~2 片并接受 ~7.6 小时，而不是加片数。

账面（终态；D2 的补跑 0 新增事件，所以这组数字与 14:31 停表时一致。
`SELECT source, status, count(*), count(DISTINCT symbol) FROM corporate_event_attempt GROUP BY 1,2`）：
baostock 共 2,604 行 / 2,599 只（`ok` 2,516 行 / 2,512 只、`empty` 72 / `banned` 4 / `not_covered` 12），
akshare 共 6,013 行 / **5,912 只 = 宇宙全覆盖**（`ok` 5,414 行 / 5,390 只、`empty` 60、`failed` 539 行 / 462 只——
539 > 462 是 append-only 台账里同一标的跨轮多次尝试的留痕）；
台账 `corporate_event_source` akshare 58,791 行 / 5,390 只、baostock 34,454 行 / 2,717 只（含票 29/58 那 362 只）；
生效表 `corporate_event` **60,078 行 / 5,539 只 / 除息日 2007-02-15 ~ 2026-11-05**，
其中生效值来自裁决的 29 行。
未跑段是 `301xxx` 之后的全部 600xxx/688xxx/920xxx（各片 `max(symbol)` 见上），
它们的 baostock 侧在库里是"从未尝试"，门禁据此把这些标的判成单源，而不是双源一致 —— 分桶没有冒充完整。
`--resume` 的三态也在案：每片 `{'done': 630~651, 'degraded': 0}`，撞上封禁那一只既不进 `done`
也不进 `degraded`（全败 ⇒ 缺席 ⇒ 下轮必重跑）。这四片是 `nohup` 起的，退出码没回落到日志里，
但熔断路径的退出码位由真实函数测试钉住（`tests/test_ticket59.py::test_ban_pierces_degradation_and_aborts_the_batch`
用真实 `summarize`/`exit_code` 断言 `EXIT_ABORTED=4` 这一位），而库里/报告里的证据（`aborted`、
`source_health.banned`、1 条 `banned` 尝试行）与之一致。

### F. 分歧按影响分级 + 第三源裁决（验收 5）

分级口径在 `quant/data/events.py`：`conflict_impact` 把两源的分歧换算成复权因子的**乘性差**，
分母用该股除息前最后一个有效收盘价（`quant/data/store.py::last_close_before`，读真实日线 parquet）。
阈值 `IMPACT_BLOCKING_RATIO = 1%`：

- 影响 ≥ 1% ⇒ `high`：门禁阻塞，必须第三源裁决；
- 影响 < 1% ⇒ `low`：留档可见，报数不阻塞；
- **影响算不出来（没有日线、没有更早的 bar、或只有配价的半个配股字段）⇒ 判 `high`**，失败关闭。
  门禁不带 `data_dir` 时把全部分歧算作 `high`，日终主链路 `run_event_gate` 保持纯 SQL 且仍然阻塞——
  分级是为了把"值得占用人"的那部分挑出来，不是为了放松。

`scripts/triage_event_conflicts.py` 的第三源是**巨潮自己的分红方案表**
`ak.stock_dividend_cninfo`——它与 akshare 主用的东财 `stock_fhps_detail_em`、以及 baostock 的
`query_dividend_data` 是三个独立出处，所以"巨潮同意其中一家"才是第三方证据，而不是同一家的另一个口径
（票 58 的 14 项裁决用的就是这条通道，本票只把它接到分级之后）。每 10 股口径 ÷ 10，按除权日匹配，逐字段比对；
**只有巨潮与恰好一个供应商在 `1e-4` 容差内一致**才自动写 `ruling` 生效值裁决。剩下的一律留给人，
状态逐个报出来：`third_disagrees`（三个口径互斥）、`no_third_value`（巨潮该字段无值，含配股）、
`mixed_winners`
（派息上 akshare 对、送股上 baostock 对，整行裁决会拼出谁都没给过的组合）、`fetch_failed`、
`no_ledger_row`、以及 **`third_agrees_both`**——两源相差 1.5e-4 时巨潮的四位小数能同时落进两边的容差，
此时挑哪个都是脚本替市场挑的，不是证据挑的。这六个状态与"抽到但没探的高影响 key"一起计入
`pending_high_tier_keys`（漏计就等于报告宣布清零而门禁还卡着）。第三源探测默认**不抽样**
（`--sample-keys 0` = 全部高影响 key），报告同时给出两级条数、分歧金额的 min/p50/p90/max 分布、
以及抽样口径（池子大小、抽了几个 key、为什么）。

**本轮普查（15:00，`data/reports/event_conflict_triage.json`，code_version `82209f0+dirty-ef093375`）**：
台账重算出 **28 条分歧 / 22 只标的**，按 1% 阈值分级：

| 档 | 条数 | 标的 | key | 影响算不出 | 处置 |
|---|---|---|---|---|---|
| high（≥1% 前收盘） | 14 | 12 | 14 | 0 | 全部第三源探测并落裁决 |
| low（<1%） | 14 | 14 | — | 0 | 留档可见，门禁报数不阻塞 |

金额分布（`--json` 里的 `distribution`，逐字段）：

- `cash_per_share` 20 条：两源差 min 0.02 / p50 0.10 / p90 0.283 / max 0.392 元每股；
  折算断点占前收盘 max **4.60%** / p50 0.80% / p90 2.13%；
- `share_ratio` 8 条：差 min 0.20 / p50 0.45 / p90 0.690 / max 0.9016；
  断点 max **47.41%** / p50 30.86% / p90 40.47%（送转分的是股，断点天然比派息大一个量级，
  这正是"按影响分级"而不是"按金额分级"的理由）。

第三源结果：14 个高影响 key **全部探测**（`probed_keys 14 / 共 14`，没有抽样缺口），
`states = {agree: 14}`、`pending_high_tier_keys = 0`、`--apply` 落 **14 条裁决 / 12 只标的**，
退出码 0。**14 条的胜出源全是 akshare**——baostock 的形状是同一除息日多算一笔方案
（000863.SZ 2018-07-26：akshare 0.201529 vs baostock 0.401529，差 0.200000 = 一整笔中期派息）
与送转翻倍（003001.SZ 2025-07-07：0.399277 vs 0.798729）。这不是"某家偶尔错"而是结构性口径差：
baostock 把同一方案按披露批次重复给出，票 58 的重复披露去重（`duplicate_observations`）吃掉了一部分，
剩下的在这里现形。库里 key 级裁决累计 29 条（`decided_at::date` 分组：11-04 的 15 条 + 本轮 14 条），
被裁决标的的生效值 `source` 现在是 `ruling`（29 行）而不是任何一家供应商。

门禁复检（真实函数 `check_event_conflicts(conn, data_dir='data')`）：
`14 条分歧、涉及 14 只标的；按影响分级（阈值 1% 前收盘）：需第三源裁决 0 条、留档不阻塞 14 条` ⇒ `ok=True`。
剩下的 14 条 low 档没有裁决、也没有被抹掉：它们仍逐条在 `list_conflicts` 的清单里可查，
只是不再占用人。

### G. 分层抽样外部对照（验收 7）

`scripts/sample_qfq_strata.py` 把"抽了哪些、为什么这样抽"写进脚本与报告，
样本只从**本轮 `corporate_event_attempt.batch ∈ (ak_1..ak_3) 且 status=ok` 且 `corporate_event` 有行**的
标的里抽（票 58 那 32 只沪深300 成分不能代替全市场）：

| 层 | 池 | 抽中 |
|---|---|---|
| 主板 / 送转 | 2,334 | 12 |
| 主板 / 纯现金 | 797 | 18 |
| 创业板 / 送转 | 1,063 | 8 |
| 创业板 / 纯现金 | 329 | 10 |
| 科创板 / 送转 | 257 | 7 |
| 科创板 / 纯现金 | 295 | 7 |
| 北交所 / 送转 | 206 | 2 |
| 北交所 / 纯现金 | 109 | 3 |
| 期中分红（跨层附加） | 探测 10 只命中 8 只 | 8 |

八个 板块×形状 层全部按配额抽满（67 只）+ 期中分红附加 8 只，跨层去重后 **75 只 ≥ 票面 60 只**，
`data/reports/qfq_strata_sample.json`（池子 5,390 只 = 本轮 `batch ∈ (ak_1..ak_3) 且 status=ok` 且有事件；
分板块 主板 3,131 / 创业板 1,392 / 科创板 552 / 北交所 315）。

**两个结构性缺口，按实情报告、不假装抽到**：

1. **配股层抽不出来**。东财 `stock_fhps_detail_em` 的返回列里没有任何配股项，巨潮分红方案表只有
   派息/送股/转增，baostock 解析器也不产出配股 ⇒ 本轮事件池里 `event_type='allotment'` 为 0 行。
   复权引擎有 allotment 分支（`(close + ratio*price)/(close*(1+ratio))`），但**没有任何数据源喂它**。
2. **期中分红只能回原始接口判定**。`parse_akshare_events` 丢弃了东财的「报告期」列，落库后中期与年度分红
   长得一样，所以抽样按 `报告期月份 ≠ 12 且有除权除息日` 探测（配额 8，探测 10 只命中），口径与证据写进报告。

**外部对照这一步没跑成，卡在源侧，不在这里掩盖**：

`scripts/validate_qfq.py` 的对照序列只有一个出处——baostock 官方前复权
（`BaostockAdapter.fetch_daily_adjusted(adjust="qfq")`，见 `scripts/validate_qfq.py:26`），
票面点名的也正是这一条。而 baostock 从 14:31 熔断之后就再没通过登录：

```
login failed!  login code 10001011 黑名单用户，请与管理员联系      # 15:35 探测
接收数据异常，请稍后再试。 login 10002007 网络接收错误              # 16:5x 起，连试三次同形
```

形状变化要说清：先是**账号级黑名单**（E 节的熔断就是它），封禁解除后落到**连接被服务端掐断**
（`10002007`，登录握手都完不成，和票 22/56 期间见过的瞬时抖动不同——后者重试 30 秒内就恢复，
这里 16:44~16:55 五次全灭）。两者都不是本票能修的：前者要找 baostock 管理员或换账号，后者是源侧对
本机/账号的拒绝。所以本票**没有**用东财 qfq 顶替——技术方案详细设计第 33 行写着"东财 qfq 与 baostock
qfq 口径不一致 ⇒ 交叉校验只用不复权价"，拿东财自己的 qfq 去验我们自己按东财事件算出的 qfq，
是拿嫌疑人给嫌疑人做不在场证明，验不出复权公式与 vendor 口径的分歧。

已备好的命令与样本（源恢复后一条命令即可跑，抽样与配额不依赖 baostock）——抽样报告里就带着
`next_command` 字段，不必谁再手拼一遍：

```bash
# data/reports/qfq_strata_sample.json:next_command（75 只符号已展开在报告里）
.venv/bin/python -m scripts.validate_qfq --symbols 000001.SZ 000028.SZ …（共 75 只） \
  --json data/reports/qfq_strata_validate.json
```

上一轮同样形态的对照（票 58 的 32 只沪深300 面板）结果是 通过 32 / 不一致 0 / 未校验 0，
最差单日收益率差 0.1106%——**那是票 58 的样本，不能拿来顶替本票这 75 只的结论**，
所以验收 7 不勾选：分层抽样（含送转/期中分红，配股层结构性空缺）已交付并留档，
外部对照这一步是 blocked，不是 pass。

### H. 重算与血缘（验收 8）

**先把第一次"静默退出"的谜底记下来，它不是崩，是票面之外的第二个洞。** 15:0x 不带 `--names`
跑全市场重算，日志只有一行就结束：

```
因子非 active：['limit_down_reversal', 'limit_shakeout', 'rps_120']
```

`scripts/recompute_factors.py:83` 的 `_resolve_names` 在没给 `--names/--strategies` 时取
**全部出厂策略引用的因子并集**，而 `:87` 要求它们都是 `active`；票 35 的三个形态因子
（`limit_down_reversal`/`limit_shakeout`/`rps_120`）注册后仍留在策略配置里、状态却已被票 37 降成
非 active ⇒ `raise SystemExit` 直接退出（码 1），loguru 那句就是全部输出。这不是复算失败，是
**默认口径已经跑不动**：从 2026-11-05 起，任何人照票 58 的命令行敲一遍都会拿到一份"什么都没发生"的
空日志。本票不改脚本行为（票 58 的模型不在本票范围内），改调用口径：显式给出注册表里 23 个
`status='active'` 因子（与票 58 重算清单同一组）。这个形状留给下一张票处理——要么策略配置摘掉
非 active 引用，要么 `_resolve_names` 把非 active 过滤掉并点名报出，两种都要比"整条命令秒退"好。

面板重算（`logs/recompute_t59.log`，15:46:58 起，`EXIT=0`，全程 54 分 19 秒）四件套：

| 口径 | 值 | 与票 58 对照 |
|---|---|---|
| 区间 | **2023-01-03 ~ 2026-10-30**（925 个交易日） | 同一区间 |
| 标的数 | **5,724** 只（`_backtest_symbols`，回看 1,150 天） | 5,724 |
| 因子数 | **23 个 active 全成功，失败 0**（没有 `失败 N 个` 那行） | 23/23 |
| 落盘行数 | **50,923,359** | 50,923,359（逐因子行数一字不差） |

逐因子行数与票 58 完全相同 ⇒ **非 NaN 形状没变**：本轮回补改变的是"这些格子里的数是多少"，
不是"哪些格子有数"。事件只动价格、不动上市/停牌覆盖，这个一致性本身就是预期形状，
如果对不上倒是该查日线覆盖被动过。

血缘与修正记录（`/tmp/lineage_before.json` vs `/tmp/lineage_after.json`，同一份 dump 脚本跑真库）：

- `factor_lineage` 84 行 → 84 行（按 `(因子, data_snapshot_date)` upsert，不涨新行是设计如此）；
- **23 个因子在快照日 2026-10-30 的 `input_hash` 全部 `30e22d210aa7… → 9f7c3171b5db…`**；
  其余 61 行（其他快照日）哈希逐一不变 ⇒ 改动只落在被重算的那一个快照日，没有波及历史血缘；
- `data_correction_log` 23 行 → **47 行**：新增 23 条 `correction_type='adjust_event'`、
  `reason='除权除息事件全市场回补（票 59）'`、`affected_start/end = 2023-01-03 / 2026-10-30`、
  `old_version=new_version=1`（因子定义没变，变的是输入数据）；第 24 条是 15:21 的前置探针
  （`momentum_20` × 2 日，`recalculation`，`30e22d21→53d818e1`，落盘 10,415 行），留着是因为
  它同时证明"哈希没变就不写修正"这条路没有滥用——探针与全量重算给出的是**三个不同**的哈希值，
  各自对应各自的输入窗口。

一处精度必须说白，不然这 23 条被读成"23 个因子都被事件改了"：`input_hash` 是
`_factor_data_hash(data)` 对**整份共享 FactorData** 取的哈希，23 个因子在同一次运行里共享它。
所以 `pb`/`pe_ttm`/`profit_yoy`/`roe_*` 这些不吃复权价的财务因子，收到修正记录的含义是
"这次重算的输入装配变了"，不是"我的取值变了"。真正被事件移动的是复权价派生的那一族，实测如下。

**波及面（真实库 + 真实日线 parquet + 真实 `AdjustmentEngine`，脚本 `/tmp/impact_check.py`）**：
判据是"回补前这只标的一条事件都没有 ⇒ 引擎返回 qfq ≡ raw；回补后按真实事件倒推 ⇒ 整段 qfq 平移"。
基准集合取三路并集（各期沪深300 成分快照 ∪ `corporate_event_source.observed_at < 2026-11-05` ∪
票 55 残留两只）= **339 只**，其余 **5,204 只**是本票首次拿到生效事件的标的。按板块等距抽 120 只
（缺日线跳过 6 只，实际计量 114 只，事件数中位 9.5 条）：

| 指标 | 值 |
|---|---|
| qfq 相对 raw 的最大偏离 | min 0.0000% / p50 **2.6344%** / p90 **31.9611%** / max **70.2500%** |
| 偏离 >0.1% 的标的 | 92 / 114 |
| 偏离 >1% 的标的 | 76 / 114 |
| 偏离恰为 0（事件都在窗口之后） | 20 / 114 |
| 最大偏离前五 | 603162.SH 70.25%（9 条）、603871.SH 68.46%（20）、300938.SZ 66.09%（10）、688486.SH 64.36%（7）、301230.SZ 59.46%（10） |

第一版这份测量把 `qfq_close` 与切片的 `close` 直接相除，得出 p50 58.9%、max 648% 的假数——
`calculate_qfq` 会把索引重置成 `RangeIndex`，而切片后的 raw 保留原位置索引，两者相除是**错位两行**的商，
NaN 满屏时反而暴露了问题（67 只"无偏离"全是假 NaN）。按位置对齐重算才是上面这张表。

耗时形状也给出来，因为它是这轮回补的后续成本：装配输入这一步 15:46:58→16:23:33 = **36 分 35 秒**，
票 58 同一条命令是 6 分 9 秒；总时长 54 分 19 秒 vs 票 58 的 17 分 29 秒。同方向发生的事是
`corporate_event` 从 6,289 行 / 362 只涨到 **60,078 行 / 5,539 只**，而复权是运行时逐标的倒推
（事件覆盖越全、要算的断点越多）。这个时段还有别的进程在抢 PG 与 `/mnt/e` 的 parquet I/O
（同一时段那份 3 只标的的探针报告也跑了 13 分钟），**没有做对照实验，所以只报数、不归因**。
重算之后门禁的 `factors` 检查仍是 `ok=true`（"23 个因子当日齐备"，见 J 节）。

### I. 回归测试（验收 9）

`tests/test_ticket59.py` 33 项，全部打真实 PG（独立 schema `ticket59_test`，表结构
`LIKE public.* INCLUDING ALL`）与真实函数：卡死用真实 `SIGALRM`、熔断计数走真实 `SourceHealth`、
整批跑动用真实 `main()` 循环、影响分级读真实 parquet 年分区、第三源比对用真实巨潮列名与每 10 股口径。
分组对应验收 1（空结果留痕/全败留痕/append-only/五档分类/门禁 detail）、验收 2（封禁穿透降级、
连续失败计数、`not_covered` 不喂计数器、卡死预算）、验收 3（进度三态往返、legacy 进度不当 done、
resume 真的重抓、**resume 轮的 `skipped_done` 与 `not_attempted` 分列**）、验收 4（分片不重不漏、
报告分桶字段）、验收 5（分级切分、无日线失败关闭、配股半个字段判 high、第三源一致才裁决、巨潮不一致留人、
巨潮与两源都一致时无胜出源、`no_ledger_row` 计入未结案、单位与送转拆字段）、验收 6（BJ 短路零请求、
`not_covered` 不当确认无事件、全源盲区是盲区不是失败）。

### J. 门禁终态与库表面板（验收 1/4 的落点）

`.venv/bin/python -m scripts.check_freshness --date 2026-10-30 --data-dir data --event-universe market`
（16:44:17 → 16:50:06，5 分 49 秒；`--data-dir` 会读真实日线 parquet 做影响分级，所以慢。
`/tmp/gate_final.txt`，**EXIT=1**）：

| 检查 | ok | detail 关键数字 |
|---|---|---|
| `daily` | ✅ | 当日覆盖 5,572/5,579（99.9%），最新 2026-10-30 |
| `factors` | ✅ | 23 个因子当日齐备（H 节重算之后仍齐） |
| `signals` | ✅ | 7 个策略当日有榜单 |
| `phantoms` | ✅ | 7 个量价因子当日幽灵值 0 |
| `events_lag` | ✅ | akshare 落后 0 / baostock 落后 5 交易日（阈值 20） |
| `events_conflicts` | ✅ | 14 条分歧（14 只）：需第三源裁决 **0** 条、留档不阻塞 **14** 条 |
| `events_coverage` | ❌ | 宇宙 5,912、有事件 5,539（93.69%）；零事件 373 只中确认无事件 23、单源确认 84、已裁决 4、已知盲区 0、**无确定答复 262** |
| `events_gap_scan` | ✅ | 信息项：32,782 个除息形态下跌日中 109 个有事件（启发式假阳性率高，不进门禁） |

`status=fail`、`failures=["events_coverage"]` —— **这一项红是本票的收尾状态，不是回归**。
262 只待办的形状在 D2 节：akshare 三轮全败（`failed: stock_fhps_detail_em 重试 4 次仍失败`）、
baostock 侧从未轮到（E 节封禁停表时它们还在 `301xxx` 之后的未跑段）。门禁拒绝把这 262 只读成
"这两家都说没分红"，正是票面第 1 条要的形状；出路两条，都不在本票范围：baostock 解封后补跑未跑段
（~3,331 只 × 8.2 秒/只，降到 1~2 片），或对这 262 只逐只显式裁决 `confirm_no_events`。

**库表面板那条 SQL 的真实库终值**（A 节原样，`/tmp/panel_check.py` 可执行副本）：

| 零事件标的 | 双源一致确认无事件 | 单源确认（另一源原因在案） | 抓过但都没答上 | 从未抓过 | 含源侧盲区申报 |
|---|---|---|---|---|---|
| 373 | 23 | 84 | 266 | **0** | 1 |

回答票面那句"这 5,250 只里有多少是真的没分红"：**被两源一致确认的 23 只**，
加上单源确认 84 只（另一源原因在案，只算一层证据）与人工裁决 4 只（688047/688506/688521/688981，
即票 58 移交、akshare 三轮没答上而 baostock 也没轮到的那 4 只）；
其余 262 只**没有资格**被算进"真没分红"。

面板与门禁的 4 只差额是口径差，不是数据矛盾：SQL 只认台账证据，门禁在其后叠加裁决
（`266 = 262 unconfirmed + 4 ruled_no_events`）；`盲区申报` 那一列在 SQL 里是 1 行
（`920177.BJ`：baostock 报 `not_covered` —— `10004011 股票代码未标识sh或sz`，akshare 报 `failed`），
门禁把它留在待办而不是"已知盲区"，因为盲区桶要求**所有**适用源都申报不覆盖，而这里还有一源只是没答上。
两边都没有把"没答上"写成"没分红"。

### 没做完的事（要说清谁欠着什么）

1. **baostock 侧只跑完 2,581/5,912 只**（台账里含探针与烟测共 2,599 只有尝试行）。四片 14:31 被账号级黑名单中止（E 节），剩下 `301xxx` 之后段
   未尝试。出路不是"再多开几片"——并发正是封禁成因——而是 1~2 片、~7.6 小时，或换账号。
   这直接压住验收 4 的"5,912 只跑完"与验收 7 的对照（两者都要求 baostock 可用），本票因此**没有全部结清**。
2. **外部对照（验收 7）blocked**：抽样与命令都在 `data/reports/qfq_strata_sample.json`，
   `validate_qfq.py` 16:5x 之后连登录握手都完不成（`10001011` → `10002007`，G 节）。
   源恢复后一条命令补上，不需要重新抽样。
3. **262 只 akshare 三轮全败的标的仍无确定答复**（J 节）。门禁红着是对的；要么 baostock 补跑给第二意见，
   要么逐只显式裁决 `confirm_no_events` 并附证据。把它们写成 `empty` 是票面明令禁止的动作。
4. **`recompute_factors` 的默认口径已经跑不动**（H 节）：出厂策略引用着 3 个非 active 因子，
   `_resolve_names` 取并集后被 `:87` 的 active 检查 `SystemExit`，日志只剩一行。本票只改了调用口径
   （显式 `--names`），没动脚本——清引用还是过滤并报出，是票 15/37 边界上的下一张票。
5. **配股分支没有数据源**（G 节）：三个源都不给配股字段，`event_type='allotment'` 在库里 0 行，
   复权引擎那条分支现在是无输入的死代码那么存在。要验它得先有一个真的会披露配股的源。
6. **面板 `input_hash` 是整份输入的共享哈希**（H 节）：23 条 `adjust_event` 修正里，
   财务因子的"输入变了"只意味着同批装配的数据变了，不意味着它的取值变了。要按因子族分别写修正，
   得先改 `_factor_data_hash` 的粒度——属票 15 的血缘口径，不在本票范围。
7. 首轮三份 akshare 报告 `data/reports/events_ak_{1,2,3}.json` 已被两轮 `--resume` 覆盖，
   首轮的逐分片数字只存在于 `logs/events_ak_*.log`（D 节表格即据此整理）；
   报表字段的历史不自动存档这件事，留给日链那张可观测性票。
