# K 线训练多周期动态切换与交易

## Context

当前实现是在创建训练前选择日线、周线或月线，并将该周期冻结整局。用户实际需要在**同一局训练中随时切换日/周/月视图，并选择当前周期买入、卖出或观望**。三种周期必须共用资金、持仓、交易记录、生涯结算和一条只能向前的时间轴，避免切换后回退时间、使用过去价格重复成交或泄露未来行情。

## 统一训练语义

- 新训练使用 snapshot v3，以同一底层日线的固定 **150 个交易日**为唯一训练区间；日/周/月是查看方式和单次操作步长，不再分别创建三局。
- 单纯切换周期只读取数据，不修改 `current_index`、revision、账户、动作或生涯。
- 日线操作：下一交易日开盘成交，推进一个交易日。
- 周线操作：当前锚点所在自然周之后的下一周首个交易日开盘成交，揭示至该周末；月线同理。周三选择周线意味着本周剩余时间和下一周都被推进，区间内不能补做交易。
- 若下一周期开盘价落在训练终点之后，则该周期的操作按钮禁用并提示切换日线完成尾段，不静默改成次日成交，也不允许时间倒退。
- 周/月操作跨越的日线逐日追加权益点，保证收益曲线和最大回撤完整；买卖仅在下一周期首日执行一次。
- 到达第 150 个交易日后自然结束；提前或自然结束仍有持仓时，始终按当前最后已揭示**日线收盘价**被动卖出。旧费用、幂等和生涯只结算一次的规则保持不变。

## 后端改造

### 1. v3 快照与周期投影

修改 `quant/kline_training.py`：

- `create_snapshot()` 冻结完整日线 `all_bars`、150 根日线训练窗口及 `training_start/training_end`，版本升级为 v3，不再保存固定 `snapshot.period`。
- 复用 `quant/stock_detail.py` 的 `build_kline()`、`_resample_daily()` 生成周/月序列；候选样本需有足够历史支持三周期指标暖机。
- 公司行为窗口仍按现有 60 日暖机加 150 日训练区间过滤，不因月线指标暖机而要求多年无公司行为，避免无股票可抽。
- v3 的 `current_index` 始终为训练日线索引，账户估值、买入持有基准、结果和强平均使用日线。
- 活跃会话返回周/月数据时，仅使用 `all_bars[:training_start + current_index + 1]` 重新聚合；当前未完成周/月生成 partial bar，OHLCV、涨跌幅及指标均不得包含未来日线。
- 每根投影 bar 保留周期内稳定 `cursor`，新增 `training_day_start/training_day_end`、`is_partial`，供买卖点及模拟边界按日线位置映射。真实日期仍只在结束后下发。

### 2. 动作、分页和持久化

修改 `quant/kline_training.py`、`quant/api/repository.py`、`quant/api/schemas.py`、`quant/api/app.py`：

- `apply_action()` 接收本次 `period`，v3 根据当前日线锚点计算 `execution_index` 和最终 `revealed_index`，校验 revision、持仓和尾段可用性后再一次性推进。
- 动作新增 `period`、`execution_index`；旧动作读取时派生为原固定周期及 `revealed_index`。数据库新增可空列，不改变旧行。
- `GET /sessions/{id}`、`GET /sessions/{id}/bars` 增加周期参数；`POST /actions` 增加周期参数。旧客户端缺省周期仍按原行为处理。
- v3 各周期使用各自稳定 cursor 分页；活跃训练仅开放训练起点之前的历史，`after` 为空，结束后开放全部冻结历史。
- 响应增加 `period_mode="switchable"|"fixed"`、当前视图周期和下一步可用状态；v3 进度明确显示已揭示交易日数。
- Repository 继续使用会话行锁和同一事务保存会话、全部新动作、逐日权益及生涯结算。新迁移同步更新 `scripts/bootstrap_db.sql`，另建增量 SQL，不重建或重算旧快照。

### 3. 旧会话兼容

- v1/v2 活跃会话继续走现有固定周期、逐根推进和旧图表索引逻辑，前端不显示周期切换。
- 所有已结束旧会话保持原结果、动作、权益和生涯账本，不重新执行 `_finish()`、结果计算或生涯结算。
- 创建接口保留旧 `period` 请求字段兼容性，仅作为新 v3 初始展示周期，不再决定训练时间轴；页面移除开局周期选择。

## 前端改造

### 1. 训练列表与操作页

修改 `web/src/pages/KlineTrainingPage.jsx`：

- 删除开始训练前的周期 Radio 和固定周期规则文案；历史记录对 v3 显示“日/周/月可切换”，旧记录显示原固定周期。
- 操作页新增日/周/月切换，进度改为“已揭示 X / 150 个交易日”，观望按钮显示“观望一日/一周/一月”。
- 当前视图周期纳入会话、分页及操作请求；提交期间禁用交易和周期切换。
- 切换时清空当前周期上下文并重新获取，不跨周期合并 cursor；用请求序号丢弃慢响应。操作成功后使其他周期的 partial bar 缓存失效，409 时重新读取当前周期。

### 2. 图表和标记

修改 `web/src/components/KLineChartView.jsx`：

- `dataVersion` 包含 session、周期和 revision，保留已经修正的 klinecharts `forward → before`、`backward → after` 映射。
- v3 交易标记按 `execution_index` 落入 `training_day_start..training_day_end` 定位；同一周/月内多个标记全部保留，强平映射到包含当前日线的 partial bar。
- 模拟开始/结束虚线按日线索引 59 和实际 `current_index` 映射到所在周期 bar。
- v1/v2 继续按原 `training_index` 定位；保持双向分页、缩放、指标和只读回溯行为。

## 测试与验收

### 自动化

修改 `tests/test_kline_training.py`、`tests/test_kline_training_api.py`、`tests/test_kline_training_career_pg.py` 及前端相关测试，覆盖：

- 周期切换无状态写入；周中/月中推进、跨周期切回日线、严格无时间回退。
- 下一周期首日开盘成交、推进终点不用于成交、跨日逐日权益和最大回撤。
- 构造当前周/月未来一日极端价格，验证 active partial bar 的 OHLCV 和指标无未来泄露，推进后才出现。
- 三周期 cursor 分页互不混用、训练尾段限制、自然/提前结束强平和生涯仅结算一次。
- PostgreSQL 恢复、revision 冲突、事务回滚，以及 v1/v2 活跃和已结束记录回归。
- 前端周期请求参数、慢响应保护、操作后刷新、多标记与旧标记兼容。

运行：`.venv/bin/python -m pytest`、`.venv/bin/ruff check quant tests`、`npm --prefix web test`、`npm --prefix web run build`、`git diff --check`，并执行真实 PostgreSQL 集成测试及增量迁移。

### 浏览器验收

1. 创建页不再要求选择周期；新局为 60/150 交易日，活跃响应无身份和真实日期。
2. 日/周/月反复切换，账户和进度不变，当前 partial 周/月线明确标识。
3. 周线买入后核对下一周首日开盘成交；切回日线能看到全部已揭示日线，买点位于实际成交日所在周。
4. 月线观望、切周线卖出，确认共享现金、持仓、费用和交易明细一致。
5. 各周期向前分页、缩放、指标无串数据；回溯双向加载，刷新后标记和成绩一致。
6. 验证尾段提示、持仓自然结束强平、提前结束不推进，以及旧训练固定周期兼容。
