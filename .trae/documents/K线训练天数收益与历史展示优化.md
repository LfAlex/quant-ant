# K 线训练天数、收益与历史展示优化

## Context

当前 v3 会话把 60 根指标预热 K 线计入固定的 150 根训练窗口，导致新训练从 `60/150` 开始，且实际只剩 90 个可推进交易日。需要把历史展示与交易进度分离：新训练可选 60/90/150 个完整交易日，从第 `1/N` 天开始；训练前历史仅用于看图和指标，可在日/周/月视图持续向前分页。同步补充当局收益盈亏、训练天数选择和按钮文案，并保留现有仓位菜单及 B/S/正T/反T 标记。

## 实施方案

### 1. 新版训练窗口与进度

- 修改 [kline_training.py](file:///Users/alex/project/personal/quant-ant/quant/kline_training.py)：`create_snapshot` 增加 `total_bars` 参数，仅接受 60、90、150，按所选 N 截取 `all_bars[start:start+N]`，随机窗口、公司行为检查和数据不足提示同步使用 N；新快照升级为 v4。
- `TrainingSession.create` 仅对 v4 设置 `current_index=0`，因此初始进度为 `1/N`，首次买入/卖出/观望仍在第 2 个交易日开盘执行并推进；日线推进 N-1 次后自然结束，周/月仍按下一自然周期首日成交并逐日揭示，尾段继续提示切日线。
- v4 初始图表数据由最近 60 根对应周期的训练前历史 K 线和第 1 个训练日开始；历史 `training_index` 为空，不计入 `visible_count`。继续复用 `_period_entries`、`_v3_bar_page` 和全局 `cursor` 向前加载，活跃会话仍禁止 `after`，周/月未完成 K 线仍只聚合已揭示日线。
- 新增 `initial_visible_bars` 属性：v4 为 1，旧版为 60；响应和图表“模拟开始”边界共用该值。旧 v1/v2/v3 的当前进度、K 线投影、成交和结果不变，不迁移或重算数据库记录。
- v4 买入持有基准从第 2 个交易日开盘计算，提前在第 1 天结束时基准为 0；旧版仍使用原第 61 根开盘基准。初始权益点对应第 1 天，后续权益曲线、自然/提前结束强平及最大回撤沿用现有逐日逻辑。

### 2. 创建参数与当局收益 API

- 修改 [schemas.py](file:///Users/alex/project/personal/quant-ant/quant/api/schemas.py)：创建请求增加 `total_bars: Literal[60,90,150] = 150`；账户响应增加 `training_return_pct`。
- 修改 [app.py](file:///Users/alex/project/personal/quant-ant/quant/api/app.py) 和 [repository.py](file:///Users/alex/project/personal/quant-ant/quant/api/repository.py)：将训练天数从请求传到 `create_snapshot`，同步 Repository 协议及错误文案。
- `account()` 按 `(total_equity / initial_cash - 1) * 100` 返回当前收益率，持仓浮盈和交易费用自然计入；N 保存在现有 snapshot/config JSON 中，无需新增数据库字段或迁移。

### 3. 前端展示与交互

- 修改 [KlineTrainingPage.jsx](file:///Users/alex/project/personal/quant-ant/web/src/pages/KlineTrainingPage.jsx)：开始按钮旁增加 60/90/150 天选择，默认 150 天并随创建请求提交；规则文案说明首个训练日为第 1 天、预热历史不占训练天数。
- 活跃训练和记录列表统一按“第 visible_count / total_bars 个交易日”显示进度；账户面板增加“当局收益率”，正数红色标注“盈利”、负数绿色标注“亏损”、零标注“持平”。
- 主按钮改为“买入”“卖出”，单击仍默认全仓，悬浮的全仓/半仓/三分之一仓/四分之一仓菜单保持不变。
- 修改 [KLineChartView.jsx](file:///Users/alex/project/personal/quant-ant/web/src/components/KLineChartView.jsx)：训练开始边界使用后端下发的 `initial_visible_bars - 1`，不再硬编码 59。现有红色 B、绿色 S 和琥珀色正T/反T已满足区分要求，保留并做浏览器回归。

## 验证

- 后端测试：覆盖三种 N 及非法值、初始 `1/N` 和 60 根历史上下文、首次次日开盘成交、N-1 次推进自然结束、三周期连续向前分页及无未来数据、周/月跨期成交、v4 基准、当前收益正负零、序列化恢复，以及 v1/v2/v3 旧语义。
- 前端测试：覆盖创建参数、进度和收益盈亏展示、训练开始边界、买入/卖出按钮与四档仓位、B/S/正T/反T标记。
- 运行 K 线训练相关 pytest、前端 Vitest 和生产构建；复用现有服务进行浏览器验收，分别创建 60/90/150 天训练，检查初始第 1 天、历史滚动、周期切换、收益颜色、买卖图标和完整自然结束流程。
