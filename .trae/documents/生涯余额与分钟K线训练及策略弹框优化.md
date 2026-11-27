# 生涯余额、分钟 K 线训练与策略弹框优化

## 一、目标与已确认口径

1. 新建训练时，将**创建瞬间的生涯账户余额**作为本局初始现金和现金余额，不再固定为 10000 元；结束仍按当前生涯余额 ×（1 + 本局收益率）复利结算，保留爆仓/暴富重置规则。
2. 个股 K 线 tooltip 增加“至今涨跌幅”，公式为：`（当前视图最后一根收盘价 / 悬停 K 线收盘价 - 1）× 100%`。
3. 个股行情只保留一个图区域，周期顺序为“分时、日 K、周 K、月 K、分钟悬停菜单”，默认日 K；分钟菜单为 1、5、10、15、30、60 分钟，位于月 K 后。
4. 修复分时空数据：本地缺失或落后于最新日线交易日时，按需从新浪拉取 1 分钟滚动数据并写入 MinuteStore；仍失败则显示明确原因，有旧数据时明确标注实际日期，不伪装实时。
5. 训练保留 60/90/150 个随机历史交易日、双盲、防未来数据、四档仓位、暂存/继续和唯一 active 规则，新增分时及 5/10/15/30/60 分钟买卖。
6. **训练最细真实数据为 5 分钟**：BaoStock 已实测可按历史日期取 5 分钟，不能取历史 1 分钟；新浪 1 分钟只有约 8 日滚动窗口。因此训练中的“1 分钟”菜单保留但禁用，提示“历史训练最小冻结粒度为 5 分钟”；个股行情仍支持 1 分钟。训练分时使用当前已揭示交易日的真实 5 分钟点，操作语义等同 5 分钟。
7. 策略列表的“编辑/查看”和“新增策略配置”均打开 Modal，页面内不再直接展开编辑器；因子选项显示中文名称和英文 key。

## 二、现状与根因

- `PgRepository.create_kline_training` 已锁定生涯账户行并限制唯一 active，但只锁定 `owner_key`，`TrainingSession.create` 仍从默认配置取得 10000 元。
- 训练 v4 以日线 `current_index` 推进，日/周/月共用账户；动作表以 `(session_id, decision_index)` 去重，无法支持同一交易日多次分钟操作。
- 个股 REST/WS 和训练 API 的周期均只允许 `day/week/month`；分时仍是独立 Tab。
- 本地分钟库实测只有 86 只股票、2026-10-30 一天、20200 行；000001.SZ 有 238 个点，600000.SH 为空。在线新浪接口对 600000.SH 可返回 1970 根，因此空态根因是本地覆盖稀疏且读取接口不补数，不是图表组件故障。
- BaoStock 实测 000001.SZ 在 2026-10-30 可返回完整 48 根 5 分钟线；1 分钟请求返回“请求数据类型不正确”。
- `StrategyPage` 初始化会自动选择策略并在列表下方直接渲染表单和 JSON；因子选项目前只显示英文 `name` 和类别，后端已经提供 `display_name`。

## 三、后端改造

### 1. 生涯余额带入新训练

涉及：`quant/kline_training.py`、`quant/api/repository.py`、`web/src/pages/KlineTrainingPage.jsx`。

- `TrainingSession.create(snapshot, initial_cash=...)` 接收 Decimal，同时写入 `config.initial_cash` 和 `cash`；旧会话仍读自身配置，10000 仅作为旧数据回退。
- 创建流程先快速检查 active，再在**不持有生涯行锁**时准备日线和分钟快照；完成后锁定生涯行、复查 active、读取 `balance`，以该值创建并插入会话，避免外部数据请求长期占锁，同时防止并发创建。
- 页面规则文案由“初始 1 万元”改为“初始资金为创建时生涯余额”，账户卡继续展示实际 `initial_cash`。结算仍复用 `settle_career`，不得用训练期末绝对权益覆盖生涯账户。

### 2. 历史分钟数据与统一个股接口

涉及：`quant/data/ingestion/baostock_adapter.py`、`quant/data/minutes.py`、`quant/stock_detail.py`、`quant/api/repository.py`、`quant/api/app.py`。

- BaoStockAdapter 新增历史 5 分钟查询和解析：`date,time,code,open,high,low,close,volume,amount`，转换为 MinuteStore 契约，时间转 Asia/Shanghai  naive datetime，volume 保持“股”，价格不复权。
- 增加纯函数分钟聚合器，统一从 1 分钟或 5 分钟基础数据生成目标周期；10 分钟从 5 分钟聚合。以上午/下午交易时段分别锚定，按交易序列分组，禁止跨午休、跨交易日聚合；OHLC 取首/最大/最小/尾，volume/amount 求和。
- 个股 `/kline` 的 period 扩展 `1/5/10/15/30/60`，分钟响应使用真实 `datetime`，并复用现有指标输出结构；分钟为原始价，响应明确 `adjust=raw`。现有 WS 仍只服务日/周/月，前端分钟视图关闭 WS。
- StockDetailService 增加共享分钟读取/补数方法：先读 MinuteStore；为空或最新分钟日期落后于最新日线交易日时调用新浪 1 分钟并写回，再读本地。分时继续返回最近有数据的一日；分钟 K 线按可用的 1 分钟窗口聚合，不承诺无法回补的更早历史。
- 有缓存但补数失败时返回缓存、实际数据日期和警告；无缓存且补数失败时返回可理解的错误，不再统一显示“暂无分钟数据”。

### 3. v5 分钟训练快照和状态机

涉及：`quant/kline_training.py`、`quant/api/repository.py`、`quant/api/schemas.py`、`quant/api/app.py`。

- 新快照版本 v5 冻结：现有日线 `all_bars/bars/training_start/training_end`，以及暖机期和完整训练窗口的 `all_minute_bars`（真实 5 分钟）。逐日校验训练日线与分钟交易日一一对应，完整交易日每天 48 根；缺数则换窗口/股票，不用新浪滚动数据拼接，不生成模拟分钟。
- `TrainingPeriod` 扩展 `intraday/5/10/15/30/60`；v1-v4 完全走原日线路径，不补分钟、不开放新周期。v5 初始仍完整揭示首个训练日，分钟游标指向首日最后一根 5 分钟线，因此首次操作从次日开始，保持现有第 1/N 天口径。
- v5 使用唯一 `minute_cursor` 指向 `all_minute_bars` 最后已揭示位置，`current_index` 由该分钟所属交易日推导。所有视图和账户共享此游标：
  - 5 分钟及分时：下一根 5 分钟开盘成交并揭示该根；
  - 10/15/30/60 分钟：下一目标周期首根 5 分钟开盘成交，并揭示到该周期末；
  - 日/周/月：下一日/周/月首根 5 分钟开盘成交，并揭示到对应周期末；
  - 从分钟切回日/周/月时，当前未结束周期只聚合已揭示分钟，标记 partial，绝不返回完整未来 OHLC。
- 最新价、持仓市值、浮动盈亏、权益曲线、强平、收益率和最大回撤均使用最后已揭示 5 分钟收盘。动作和往返记录增加分钟游标，支持同日多次交易；结束后才开放身份和真实 datetime，活跃训练只给脱敏序号及 HH:MM。
- API schema 同步扩展周期、会话 `minute_cursor`、动作分钟游标和 K 线可选 datetime；旧字段保留以兼容 v1-v4。进度仍按已触及交易日/总交易日展示。

### 4. 数据库迁移与持久化

涉及：新增一份日期化迁移 SQL、`scripts/bootstrap_db.sql`、`quant/api/repository.py`。

- `kline_training_session` 增加可空 `minute_cursor`，旧会话为 NULL。
- `kline_training_action` 增加 `action_seq`、decision/execution/revealed 三个分钟游标；按现有 `action_id` 顺序回填旧数据的 `action_seq` 后设非空，新增 `(session_id, action_seq)` 唯一约束。
- 保存动作改为按 `(session_id, action_seq)` 幂等写入，替代 `(session_id, decision_index)` 去重；周期 CHECK 扩至新周期。bootstrap 与迁移保持一致，不清空任何现有训练、操作或结算数据。

## 四、前端改造

### 1. 个股和训练图表

涉及：`web/src/pages/StockDetailPage.jsx`、`web/src/components/StockKLineChart.jsx`、`web/src/components/useStockKline.js`、`web/src/components/KLineChartView.jsx`、`web/src/pages/KlineTrainingPage.jsx`。

- 个股移除独立分时 Tab，以同一工具栏和图区域切换分时/日/周/月/分钟；默认日 K，分钟 Dropdown 放在月 K 后。分时显示价格、均价、成交量和昨收线；分钟 K 线复用 StockKLineChart，分时及分钟关闭日周月 WS，复权控件禁用并标注“分钟原始价”。
- `toChartData` 同时支持 date 和 datetime；`buildCandleTooltip({current, latestClose})` 增加“至今涨跌幅”，个股和训练均传当前已展示数组最后收盘，不能用完整快照的未来收盘。
- 训练使用相同周期排列；v5 开放分时和 5/10/15/30/60，1 分钟禁用并解释，v1-v4 只显示原日/周/月。分时图使用当前已揭示交易日的 5 分钟点，买卖/观望直接沿用当前周期提交。
- K 线分页、开始/结束边界和 B/S 标记增加分钟游标映射；同日多笔交易按 action_seq 区分，避免标记和表格 key 相互覆盖。账户、提前结束、暂存/继续和生涯复利结算交互保持不变。

### 2. 策略配置 Modal

涉及：`web/src/pages/StrategyPage.jsx`。

- 将现有选择工具栏、校验错误、配置表单、JSON 和血缘区域整体移入宽 Modal，不另写一套配置逻辑。
- 初始化仅加载列表和因子，不自动选择、不自动弹窗；列表“编辑/查看”加载详情后打开，新增初始化默认配置后打开。
- 保存成功关闭 Modal 并刷新列表；克隆成功打开新草稿编辑；删除仅刷新，若删除当前编辑项则清空并关闭，不自动选择下一条。取消只关闭，下次打开重新加载/初始化，避免残留脏状态。
- 因子 AutoComplete 的 value 仍为英文 `name`，label 改为 `display_name（name） · category`，搜索同时匹配中文和英文。

## 五、验证

1. 后端单元/API：生涯非 10000 余额创建、并发只创建一个 active、旧会话资金不变、复利及爆仓/暴富；BaoStock 5 分钟解析、1/5 基础数据聚合、10 分钟和午休边界、缺数拒绝窗口。
2. v5 状态机：各周期下一周期开盘成交、同日分钟多次加减仓、跨日/周/月切换、部分 K 线、游标持久化、动作幂等、最后已揭示分钟强平和权益、防未来身份/日期/OHLC 泄露；v1-v4 回归不变。
3. PG 测试：迁移后旧动作回填、分钟游标和 action_seq 持久化、暂存恢复、结算仅一次。
4. 前端测试：tooltip 公式、默认日 K、统一菜单和禁用状态、分时数据/警告、训练分钟操作参数、策略初始化不弹窗及新增/保存/克隆/删除流程、因子中英文显示搜索。
5. 执行相关 pytest、前端 Vitest 和 `npm run build`；浏览器验收个股各周期、分时补数、训练分钟买卖与策略 Modal。现有服务按需重启，但**不执行清库**；此前清库请求仍需单独明确确认。
