# K 线训练多周期与历史回溯增强

## Context

现有训练只展示 150 根日线，提前结束仅按持仓市值结算，列表、操作和复盘也混在同一页面。本次需要让训练图表具备完整历史上下文、明确模拟边界和最终卖出记录，同时支持日线、周线、月线训练，并将操作页与只读回溯页分开。

## 实施口径

- 创建每局时选择日线、周线或月线，周期写入会话配置并在本局固定；买卖和观望均推进当前周期的一根 K 线，仍按下一根开盘价成交。
- 活跃训练可向前加载模拟区间之前的历史，但不能加载当前进度之后的行情、真实日期或股票身份，继续保持双盲；结束回溯可向前、向后加载全部冻结历史。
- “模拟开始”虚线位于初始 60 根与首次可操作位置之间；“模拟结束”虚线位于实际结束根。提前结束时，后续训练窗口及窗口外历史只能在回溯中查看。
- 自然结束和提前结束时，如果仍有持仓，均按最后可见 K 线收盘价全部被动卖出，计提现有卖出费用、闭合往返并生成卖出标；不额外推进 K 线。
- 已结束旧会话不重算成绩、不补强平、不重复结算生涯；旧活跃会话仍按日线处理。没有上下文的新分页能力对旧会话返回 `has_more=false`。

## 实施步骤

### 1. 多周期快照与不可变历史上下文

修改 [kline_training.py](file:///Users/alex/project/personal/quant-ant/quant/kline_training.py)：

- `create_snapshot()` 接收 `period=day/week/month`，复用 [stock_detail.py](file:///Users/alex/project/personal/quant-ant/quant/stock_detail.py) 的 `build_kline_frame()` 和现有周/月聚合、指标计算，不另写一套指标算法。
- 快照升级为 v2，保存全部冻结 `all_bars`、训练窗口起止位置和周期；`TrainingSession.bars` 对 v2 返回训练窗口，对 v1 继续返回原 `snapshot["bars"]`。
- 先清洗日线，再聚合周期并计算指标。随机窗口仍保留 60 根暖机和 150 根训练数据；公司行为过滤按窗口覆盖的真实日线日期范围判断，不能只比较周/月末日期。数据不足时换候选股票，不降低周期或训练根数。
- 创建 API 接收 `{"period":"day|week|month"}`，缺省日线；列表、详情和规则文案显示本局周期。

### 2. 统一强制平仓与持久化

修改 [kline_training.py](file:///Users/alex/project/personal/quant-ant/quant/kline_training.py) 和 [repository.py](file:///Users/alex/project/personal/quant-ant/quant/api/repository.py)：

- 从 `apply_action()` 提取共享卖出逻辑，普通卖出与强制平仓共同计算费用、现金、持仓和往返收益。
- `_finish()` 在计算结果和生涯结算前执行必要的强制平仓，动作记录增加 `forced=true`、`price_source=close`；更新同一 K 线最后的权益点，避免重复横坐标。
- 提前结束改用完整 `_save_kline_training_session()`，确保持仓、现金、动作、往返和权益曲线与自然结束一样完整落库，再执行现有同事务生涯结算。
- 新增迁移脚本并同步 [bootstrap_db.sql](file:///Users/alex/project/personal/quant-ant/scripts/bootstrap_db.sql)：动作表增加 `forced`、`price_source`，移除 `(session_id, revealed_index)` 唯一约束，允许同一成交根保留“正常操作 + 被动卖出”；保留每个决策根只能操作一次的约束。

### 3. 服务端分页与双盲裁剪

修改 [repository.py](file:///Users/alex/project/personal/quant-ant/quant/api/repository.py)、[schemas.py](file:///Users/alex/project/personal/quant-ant/quant/api/schemas.py) 和 [app.py](file:///Users/alex/project/personal/quant-ant/quant/api/app.py)：

- 增加训练 K 线分页端点，按稳定 `cursor`、`direction=before|after`、`limit` 返回数据及前后 `has_more`。
- 活跃会话只允许返回训练起点之前的上下文，响应移除真实日期、身份和当前进度之后的数据；结束会话可返回全部历史，包括提前结束时尚未揭示的训练窗口。
- 分页数据带独立全局游标和可空 `training_index`，买卖标仍按训练索引对齐，前置数据插入后不能造成标记偏移。
- 保持现有会话、动作、生涯接口幂等及行锁事务不变。

### 4. 独立训练页、只读回溯页与图表增强

修改 [App.jsx](file:///Users/alex/project/personal/quant-ant/web/src/App.jsx)、[KlineTrainingPage.jsx](file:///Users/alex/project/personal/quant-ant/web/src/pages/KlineTrainingPage.jsx)、[KLineChartView.jsx](file:///Users/alex/project/personal/quant-ant/web/src/components/KLineChartView.jsx)，并按职责新增训练详情页组件：

- `/kline-training` 仅显示生涯账户、周期选择、新建入口和历史列表。
- `/kline-training/:sessionId` 为独立操作页，不再重复显示历史列表；`/kline-training/replay/:sessionId` 为独立回溯页，根据会话状态纠正错误入口。
- 回溯页不渲染买入、卖出、观望、提前结束控件，也不调用相关写接口；仅展示图表、账户、被动卖出记录、成绩和生涯结算。
- 使用 klinecharts 现有 `setLoadDataCallback` 双向加载，合并去重、避免并发乱序，并保持当前视口；活跃页禁止向后加载未来，回溯页开放双向历史。
- 新增模拟起止竖直虚线 overlay；复用 `buildTradeOverlays()` 生成普通买卖和被动卖出标，前置加载后按 `training_index` 重新定位。操作明细将被动卖出明确标为“被动卖出”。

## 验证

1. 后端单元测试：日/周/月聚合与下一周期开盘成交、窗口公司行为过滤、数据不足候选跳过、两种结束的强平费用与往返、生涯只结算一次、旧会话兼容。
2. API 与真实 PostgreSQL 测试：活跃分页无身份、真实日期和未来数据；回溯可获取后续历史；同一成交根正常动作与强平动作均能保存；提前结束完整持久化、并发与失败回滚不退化。
3. 前端 Vitest：周期请求、分页合并去重、前置加载后标记位置、起止虚线、被动卖出文案、回溯只读及路由跳转。
4. 浏览器分别创建日线、周线、月线训练，完成买卖和观望；验证活跃向前加载、无未来泄露，自然/提前结束强平卖标，回溯前后滑动、模拟边界、刷新恢复及无操作入口。
5. 执行全量 pytest、前端测试、Ruff、生产构建和 `git diff --check`，重启 8000/5173 服务后完成最终验收。
