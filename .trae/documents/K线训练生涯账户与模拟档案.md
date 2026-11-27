# K 线训练生涯账户与模拟档案

## Context

现有双盲训练已经具备每局独立账户、收益率结算、历史会话、真实身份与日期揭示，以及 K 线买卖点复盘。本次新增一套跨训练持续累计的模拟生涯账户，使用户能看到长期复利、亏损、爆仓和暴富重置结果，同时永久保留每局结算账本。

## 业务口径

- 保留每局 100 万元的统一训练本金和现有撮合规则，不直接用生涯余额重新撮合，避免高价股和 100 股整手限制改变训练可比性。
- 新增单实例 `local` 生涯账户，初始余额 10000 元。每局自然结束或提前结束时，按该局包含费用及期末盯市的 `training_return_pct` 复利结算：`settled_balance = balance_before × (1 + return_pct / 100)`。
- 仅在会话结束时结算和判断阈值；进行中及浮动权益不影响生涯账户。
- 结算后余额 `< 1000` 为爆仓，`>= 1000000000` 为暴富。两者均把当前可用余额重置为 10000 元，并进入下一轮。
- 分开记录三个指标：亏损局数（结算收益率 `< 0`）、爆仓次数、暴富次数。触发重置前余额、重置后余额和原因永久保留。
- 每局最多结算一次；重复请求、刷新和复盘不得重复记账。上线前已经结束的会话不回填，生涯从 10000 元开始，旧记录仍可正常复盘。
- 股票、真实时间范围、训练收益率和操作明细继续复用现有会话快照及结果，不复制未来 K 线，不另建一套买卖点数据。

## 数据库与领域计算

1. 新增事务化迁移 `scripts/migrate_kline_training_career_20261116.sql`，并同步 `scripts/bootstrap_db.sql`。
2. 新增 `kline_training_career_account`：
   - `owner_key` 主键、当前 `balance`、`cycle_no`。
   - `loss_count`、`bankruptcy_count`、`windfall_count` 及时间戳。
   - 初始化 `local` 账户为 10000 元、第 1 轮、各计数为 0。
3. 新增 `kline_training_career_settlement`：
   - `session_id` 唯一并关联现有 `kline_training_session`，作为幂等约束。
   - 保存 `owner_key`、`cycle_no`、训练收益率、结算前余额、应用收益率后的余额、重置后余额、重置原因和结算时间。
   - 按账户及结算序号建立账本索引；通过会话关联读取股票、日期和成绩，不重复保存快照或操作。
4. 新增小型纯计算模块 `quant/kline_career.py`，冻结 10000、1000、10 亿规则常量，用 `Decimal` 计算结算余额、重置原因、重置后余额及是否亏损，便于覆盖边界测试。

## Repository 与事务

修改 `quant/api/repository.py`：

- 增加 `get_kline_training_career()`，返回当前余额、轮次、三项计数、规则阈值和更新时间。
- 增加私有结算方法，在自然结束所在的 `act_kline_training()` 和提前结束的 `finish_kline_training()` 中调用。
- 沿用现有会话 `SELECT ... FOR UPDATE`，再锁生涯账户；先检查唯一结算记录，再计算、写账本、更新账户和计数。
- 会话结束、最后一条操作、生涯账本和账户更新必须在同一事务提交；任一步失败全部回滚。
- 不同会话同时结束时通过账户行锁串行更新，防止丢失余额或重复增加计数。
- 扩展现有会话详情和历史摘要投影：已结束记录附带 `career_settlement`，历史摘要增加已揭示的 `start_date`、`end_date`；活跃响应仍不得包含身份、真实日期或生涯结算信息。
- 更新 Repository 协议及测试 Fake，保持现有五个训练端点行为不变。

## API 与 Schema

修改 `quant/api/app.py`、`quant/api/schemas.py`：

- 新增 `GET /api/kline-training/career`。
- 新增生涯账户和生涯结算响应模型，金额及规则字段由后端返回。
- 在现有会话响应与摘要中加入可选 `career_settlement`，摘要加入真实起止日期。
- 复用 `GET /api/kline-training/sessions` 和 `GET /api/kline-training/sessions/{session_id}` 查询模拟档案及复盘，不新增重复的记录或买卖点接口。

## 前端

修改 `web/src/pages/KlineTrainingPage.jsx`，必要时补充现有样式：

- 在标题下增加“模拟生涯账户”卡片，与每局“训练账户”明确区分，展示当前余额、当前轮次、亏损局数、爆仓次数、暴富次数和重置规则。
- 自然结束或提前结束成功后刷新生涯账户与训练历史；普通买卖、观望不重复请求生涯接口。
- 训练结果增加本局生涯结算：结算前余额、应用收益率后余额、重置后余额；爆仓和暴富使用不同标签与提示。
- 现有历史列表补充真实时间范围和生涯结算信息，保留股票、收益率及“查看复盘”入口。
- 复盘继续进入 `/kline-training/:sessionId`，复用 `KLineChartView` 和 `buildTradeOverlays()` 根据现有 `session.actions` 生成买卖点；不根据生涯账本重新推算交易点。
- 在 `KlineTrainingPage.test.js` 增加账户展示、结算文案、结束刷新和历史映射测试；沿用 `KLineChartView.test.js` 验证买卖点位置。

## 验证

1. 纯计算测试：正收益复利、零收益、亏损、`-100%`、999.999999 爆仓、恰好 1000 不爆仓、恰好 10 亿暴富、重置 10000、三项计数口径。
2. Repository/真实 PostgreSQL 测试：自然结束与提前结束均只结算一次、重复结束不重复扣账、事务失败回滚、并发结束账本连续、爆仓和暴富后进入新一轮、历史账本不随后续余额变化。
3. API 测试：生涯响应、结束详情与刷新后的结算一致、历史包含股票/区间/收益率，活跃响应继续保持双盲。
4. 前端测试及生产构建；随后执行全量 `.venv/bin/python -m pytest`、`.venv/bin/ruff check quant tests`、`npm --prefix web test`、`npm --prefix web run build`。
5. 浏览器验收：生涯卡片初始 10000 元，结束训练后余额和亏损计数更新，历史记录可回看股票、真实区间和买卖点；通过测试数据分别验证爆仓、暴富提示及重置后 10000 元。
