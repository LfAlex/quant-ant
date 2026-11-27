# 45: 分钟线存储（ClickHouse + Parquet 回退）

**What to build:** `quant/data/minute_store.py` 定义 `MinuteStore` 协议；`ClickHouseMinuteStore`（clickhouse-connect 可选依赖）+ `ParquetMinuteStore`（`data/minute/date=/symbol=.parquet` 回退）。Redis 可选缓存封装。提供写入/读取/可用性探测；docker-compose 增加 ClickHouse/Redis 服务。

**Blocked by:** 44

**Status:** done

- [x] 无 ClickHouse 时自动回退 Parquet，接口一致
- [x] 分钟线读写按日期/标的过滤
- [x] 数据缺失返回空而非异常
- [x] docker-compose 可起 CH/Redis（不强制）
- [x] 单测：两种实现同契约

**执行备注：** 分钟数据不在本票抓取，只做存储抽象。

## 实现

| 文件 | 内容 |
| --- | --- |
| `quant/data/minute_store.py` | `MinuteStore` 协议、两种实现、Redis 缓存、工厂与规范化函数 |
| `quant/core/config.py` | ClickHouse / Redis / 缓存 TTL 配置项 |
| `.env.example` | 分钟线存储可选环境变量示例 |
| `deploy/docker-compose.yml` | ClickHouse 24.8 + Redis 7（含健康检查与持久卷） |
| `pyproject.toml` | 可选依赖组 `[minute]`：`clickhouse-connect>=0.7`、`redis>=5` |
| `tests/test_ticket45.py` | 18 条契约/缓存/回退测试 |

## 存储契约

- 列：`datetime, symbol, open, high, low, close, volume, amount`；数值列统一 `float64`，
  `volume` 单位为股（非手）。
- `datetime` 为 Asia/Shanghai 无时区本地时间；带时区输入自动换算后落库。
- 写入按 `(symbol, datetime)` 去重，后写覆盖先写；空表写入返回 0。
- 读取 `symbols` 支持字符串或序列，大小写不敏感；`start`/`end` 支持 `date`/`datetime`/
  字符串，纯日期 `end` 视为当天 23:59:59.999999。
- 无数据、空标的列表返回带标准列的空表；仅“起始晚于结束”“缺列”抛
  `MinuteStoreError`。
- `available()` 探测失败返回 `False`，不抛异常。

Parquet 布局：

```
data/minute/date=YYYY-MM-DD/symbol=XXXXXX.XX.parquet
```

ClickHouse 表（首次使用时自动 `CREATE TABLE IF NOT EXISTS`）：

```sql
CREATE TABLE IF NOT EXISTS `quant`.`minute_bar` (
  datetime DateTime('Asia/Shanghai'),
  symbol LowCardinality(String),
  open Float64, high Float64, low Float64, close Float64,
  volume Float64, amount Float64
) ENGINE = MergeTree
PARTITION BY toYYYYMM(datetime)
ORDER BY (symbol, datetime)
```

数据库名/表名使用白名单正则校验，避免 SQL 标识符注入。

## 选择与回退

```python
from quant.core.config import get_settings
from quant.data.minute_store import create_minute_store

store = create_minute_store(get_settings())
store.write(frame)
bars = store.read(symbols="600000.SH", start="2026-10-30", end="2026-10-30")
```

- 配置 `QUANT_CLICKHOUSE_HOST` 且探测成功 → ClickHouse；否则告警并回退 Parquet。
- 配置 `QUANT_REDIS_URL` 时叠加读缓存：键含底层版本号，写入后版本递增即失效；
  Redis 连接/读写异常自动降级直读，不影响主流程。
- 安装可选依赖：`.venv/bin/pip install -e '.[minute]'`；未安装时 ClickHouse 实现
  返回不可用，工厂自动回退，不影响现有环境。

## 启动依赖（可选）

```bash
docker compose -f deploy/docker-compose.yml up -d
docker compose -f deploy/docker-compose.yml config --quiet   # 已验证通过
```

当前环境没有本地 ClickHouse/Redis 镜像，本票未实际启动容器；配置语法已用
`docker compose config` 校验。真实部署时按 `.env.example` 配置主机与端口即可。

## 测试

```
.venv/bin/python -m pytest tests/test_ticket45.py -q
18 passed
.venv/bin/python -m pytest -q
650 passed
```

两种实现（Parquet 与注入假客户端的 ClickHouse）跑同一组契约测试：写入/读取往返、
标的与日期过滤、空数据、重复写入覆盖、缺列与非法区间、可用性探测；另有 Parquet
分区布局、ClickHouse SQL/建表/标识符校验、时间规范化、工厂回退与 Redis 命中/失效/
故障降级测试。

## 真实数据冒烟

用 600000.SH 2026-10-30 真实日线（开 9.98、收 10.02、成交量 648,865 手）确定性拆成
5 根分钟线，仅用于存储验证（本票不抓分钟行情）：

```
store=ParquetMinuteStore available=true written=5 read=5 filtered=5
missing=0（返回标准 8 列空表）
partition=data/reports/ticket45/parquet/minute/date=2026-10-30/symbol=600000.SH.parquet
fallback(127.0.0.1:59999)=ParquetMinuteStore
```

JSON 见 `data/reports/ticket45/minute_store_smoke.json`。

## 限制

- 未接入真实分钟行情源；本票只做存储抽象与回退。
- ClickHouse 契约测试使用注入的假客户端，未对真实 CH 服务做集成测试；
  可选依赖 `clickhouse-connect` / `redis` 当前未安装。
- Redis 缓存为读缓存，不做分布式锁；多写者并发写同一分区时 Parquet 采用
  后写覆盖，ClickHouse 由读取端去重，未做跨进程事务协调。

## 2026-11-02 复核：存储契约已交付，**库里一条真实分钟线都没有**

`data/minute/` 目录为空（0 个 `date=` 分区）。本票只交付存储抽象（票面已写明
「分钟数据不在本票抓取，只做存储抽象」），但**没有任何后续票负责抓取**：
`grep -rn "MinuteStore" scripts/` 只有 `replay_confirm.py` 的读取侧，没有写入侧脚本。

后果落在票 46：回放 CLI 的分钟线优先分支永远走不到，
`data/minute` 为空 ⇒ 每条回放都退到「真实日线合成的分钟路径」，
而票 46 票面把「replay 模式可零人工跑通一个交易日」记作通过——
跑通是真的，跑的是合成数据这一点票面没写。补齐抓取见票 45 后续任务
（`scripts/ingest_minutes.py`），并在回放报告里显式标注 `synthetic`。

## 2026-11-02 交付：抓取侧 `scripts/ingest_minutes.py`

补上写入侧。源为**新浪** `ak.stock_zh_a_minute`（东财 push2his 分钟历史不可达）：

- 标的清单 = 待确认候选（`next_day_confirm` 中早于采集日的最近一个条件日）
  ∪ 当日 `strategy_signal` ∪ 当日 `limit_pool`。
  第一版只取后两者，会把「今天要确认、昨天上榜」的标的漏掉——差一天就是整日缺数据，
  已加回归测试 `test_minute_ingest_candidates_include_pending_confirmation_day`。
- 存储走 `create_minute_store(settings)`（本票的 Parquet/ClickHouse 契约，未新增落库路径）。
- 不复权入库：复权口径由 `AdjustmentEngine` 在读取侧统一处理（`quant/data/minutes.py` 已注明）。

实测（2026-11-02 收盘后采集 2026-10-30）：

```
分钟线入库：83 只标的，period=1，workers=4
成功 83 / 空 0 / 失败 0，共 19486 行，覆盖 1 个交易日
```

**源的硬限制**：新浪只给固定约 1970 根滚动窗口——1min ≈ 8 个交易日、5min ≈ 41 个，
窗口外**永久缺失且不可回补**。因此本脚本必须每日收盘后跑（调度接入见票 24），
且任何「历史分钟线」需求都不应承诺由该源满足。

同日修掉的存储缺陷（会让所有按日期字符串读取的回放读到空）：
`ParquetMinuteStore._format_bound` 原先只对 `date` 对象放宽 end 边界，
`end="2026-10-30"` 被当成 00:00:00，当天 238 根 bar 全部被过滤掉。
现按「不带 HH:MM 即为纯日期」判定放宽到当天最后一刻，
回归见 `test_pure_date_string_end_covers_whole_day`（票 45 套件 26 项通过）。
