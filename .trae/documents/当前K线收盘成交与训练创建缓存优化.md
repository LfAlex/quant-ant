# 当前 K 线收盘成交与训练创建缓存优化

## Context

当前训练在 `apply_action()` 中固定使用下一周期开盘价，导致 B/S 标记和成交记录落到下一日、下一周、下一月或下一分钟 K 线。用户希望买卖发生在操作时看到的当前 K 线，同时需要解释并改善新建训练长时间等待的问题。

新建训练目前随机选取最多 50 个候选，串行读取日线、调用 Baostock 下载训练窗口的 5 分钟历史，再严格要求每个交易日恰好 48 根；数据不完整就继续下一候选，外部请求及重试是主要耗时来源。

## 成交语义

- 买卖统一使用**当前已揭示 K 线的收盘价**成交；周、月和聚合分钟周期使用当前已揭示部分的最后一根收盘价，不读取未来数据。
- 成交记录的 `execution_index` / `execution_minute_cursor` 指向操作时的当前 K 线，随后仍推进到下一周期，避免在同一根 K 线上反复交易。
- 观望只推进，不产生成交；最后边界、自然结束和提前结束的现有强平规则保持不变。
- v1～v5 快照无需迁移，历史 `open` 成交记录原样保留；旧会话恢复后的新操作使用 `current_close`，运行配置同步更新。

## 实施步骤

1. **修改训练状态机**：[kline_training.py](file:///Users/alex/project/personal/quant-ant/quant/kline_training.py)
   - 调整 `_step_indices()`、`_v5_step()` 和 `apply_action()`：执行位置固定为 decision 位置，揭示位置按原规则推进。
   - 成交价由 `next_bar["open"]` 改为当前日 K 或当前分钟 K 的 `close`，`price_source` 改为 `close`，同步资金不足及尾段提示。
   - 保持权益曲线逐根推进、revision 和结束处理不变。

2. **修正标记与操作记录展示**：[KLineChartView.jsx](file:///Users/alex/project/personal/quant-ant/web/src/components/KLineChartView.jsx)、[KlineTrainingPage.jsx](file:///Users/alex/project/personal/quant-ant/web/src/pages/KlineTrainingPage.jsx)
   - 新 `close` 操作按 execution 位置绘制 B/S；旧 `open` 操作仍按原 revealed 位置绘制，避免历史标记漂移。
   - 新操作明细只突出当前成交 K 线，旧记录保留原成交/揭示展示。
   - 将“下一周期开盘成交”等文案改为“当前已揭示 K 线收盘成交”。

3. **减少创建等待并说明原因**：[repository.py](file:///Users/alex/project/personal/quant-ant/quant/api/repository.py)
   - 复用现有 `create_minute_store()` 的 Redis → ClickHouse/Parquet 读取链路，分钟数据先读缓存并通过原有 `create_minute_snapshot()` 完整性校验。
   - 缓存未命中时才调用 Baostock；外部数据通过同样校验后写回 MinuteStore，不编造数据、不放宽每天 48 根要求、不改变随机候选顺序。
   - 保留必要的后续候选回退，避免为了限制耗时降低创建成功率；记录候选数、缓存命中、外部请求和总耗时，便于后续实测。
   - 创建页补充“首次下载并校验真实分钟历史可能较慢，缓存命中会更快”的加载说明。首次外部下载仍可能等待，不宣称缓存能消除首次耗时。

## 验证

- 更新 `tests/test_kline_training.py`、API/PG 测试：覆盖日/周/月、分时和各分钟周期均按当前已揭示收盘价成交，execution 位于 decision，推进和权益曲线不回归；覆盖部分聚合 K 线、尾段、旧会话恢复及历史 open 动作。
- 为仓储缓存命中、回源、无效数据不写缓存增加测试，调整现有 Baostock mock。
- 更新前端标记和操作时间测试，运行 Ruff、相关 Pytest、前端 Vitest 与生产构建。
- 浏览器在同一局切换日/周/月及分钟周期，确认成交价等于操作前当前 K 线收盘价、B/S 留在该 K 线、随后正常推进；打开旧训练确认历史记录和标记不漂移。
