# 50: 报备材料生成 + P5 演练

**What to build:** `scripts/p5_drill.py`：生成程序化交易报备材料（策略名称/版本、服务器信息、风控参数、联系方式模板），执行 Kill Switch/断线/违规单演练并输出报告。材料中敏感信息脱敏，不落库明文密钥。

**Blocked by:** 49

**Status:** done

- [x] 报备材料可导出 Markdown/JSON 且字段齐全
- [x] 演练覆盖 Kill Switch、断线、红线拒绝
- [x] 演练报告含时间线与通过/失败项
- [x] 不包含真实密钥/账户号（脱敏测试）
- [x] CLI 默认 dry-run

**执行备注：** 真实报备提交为人工步骤，系统只生成材料。

## 实现

| 文件 | 内容 |
| --- | --- |
| `quant/trading/filing.py` | 报备材料模型、脱敏、P5 演练、Markdown/JSON 渲染与导出 |
| `scripts/p5_drill.py` | 材料生成与演练 CLI（默认 dry-run） |
| `quant/trading/__init__.py` | 对外导出 |
| `tests/test_ticket50.py` | 17 条测试 |

## 报备材料

按《程序化交易管理实施细则》报告六类信息组织，导出包含七个部分：

| 部分 | 字段 |
| --- | --- |
| 策略与软件 | 名称、版本、类型、执行方式、开发主体、最高申报速率、单日最高申报笔数、高频档位 |
| 账户与服务器 | 脱敏账户、账户类型、券商、网关、服务器地址/所在地、操作系统、Python 版本 |
| 资金信息 | 规模、来源、杠杆 |
| 风控参数 | 五条盘前风控、验证通道单笔上限、撤单比例红线、不可撤单窗口、拉抬阈值、对倒阈值、Kill Switch 回撤阈值 |
| 联络信息 | 联系人/电话/邮箱模板（脱敏） |
| 备注 | 附加说明 |
| 提交说明 | 券商 5 个交易日转报、变更报告时限、高频额外义务 |

`FilingMaterial.to_json()` / `render_markdown()` 直接输出脱敏内容，**没有关闭
脱敏的开关**；`export_materials` 一次写 `filing_material.{json,md}` 与
`p5_drill_report.{json,md}` 四份文件。

触及高频档位（≥300 笔/秒或单日 ≥20000 笔）时材料标记 `high_frequency=true`，
CLI 额外提示需补充服务器所在地、测试报告与应急方案。

## 脱敏

| 对象 | 规则 |
| --- | --- |
| 账户号 | 保留前 2 后 2，中间替换（≤4 位全替换） |
| 手机号 | `138****8000` |
| 邮箱 | `z***@example.com` |
| 姓名 | `张*` |
| 证件号 | 18 位身份证号按账户规则遮蔽 |
| 密钥 | `password/token/secret/api_key/密码/口令/密钥/令牌` 值替换为 `[REDACTED]` |
| 结构化数据 | `sanitize()` 递归处理，敏感键直接替换，账户/手机/邮箱按键名遮蔽 |

脱敏在材料构建时执行；联系人未填写时保留 `【待填写】` 占位，不误伤模板。
`missing_material_fields()` 检查必填字段并返回缺失列表。

## P5 演练

`run_drills()` 在本地仿真网关上执行三步，任何异常都落为失败项而不中断整场：

1. **手动 Kill Switch**：触发后 `GuardedGateway.submit` 必须抛 `TradingHalted`，
   且底层网关 `submit` 调用次数为 0；
2. **断线/暂停**：网关状态为 `PAUSED` 时心跳自动触发 Kill Switch（`source=auto`），
   下单被拒且不触达底层；
3. **六类红线**：构造撤单窗口、拉抬、对倒、撤单比例、未成交、涨停大单六个
   场景，要求预检命中集合与六类代码完全一致。

报告包含开始/结束时间、时间线（start → 三步 → finish）、每步通过/失败、
耗时、详情与证据；`report.passed` 为所有步骤的与。

## CLI

```bash
# 默认 dry-run：本地演练 + 打印材料/报告
.venv/bin/python -m scripts.p5_drill \
  --strategy "quant-ant 多因子策略" --version 0.1.0 \
  --broker 示例券商 --account-id 9876543210 \
  --funds-scale "50 万元" --funds-source 自有资金 --leverage 无 \
  --contact-name 张三 --contact-phone 13800138000 \
  --contact-email zhangsan@example.com

# 导出四份脱敏文件
... --out-dir data/reports/p5

# JSON 输出
... --json

# 仅验证实盘网关前置条件；演练仍为本地仿真
... --live
```

`--live` 失败时打印安装/账户前置条件并退出 2；即使连接成功，也不会产生真实
委托。CLI 没有跳过人工步骤或明文导出的参数。

## 测试

```
.venv/bin/python -m pytest tests/test_ticket50.py -q
17 passed
.venv/bin/python -m pytest -q
796 passed
```

覆盖：材料七部分字段与 JSON 结构、必填字段缺失、模板占位、账户/手机/邮箱/
姓名/证件/密钥脱敏、递归 `sanitize`、策略校验与高频边界、风控默认值、
演练三步全通过且六类红线全覆盖、报告时间线与失败捕获、四文件导出无明文、
CLI 默认 dry-run 不连接网关、CLI `--live` 缺 SDK 退出 2、高频提示与 JSON 输出。

## 演练结果

- dry-run 导出：账户 `9876543210` → `98******10`，手机 `138****8000`，
  邮箱 `z***@example.com`，备注中的 `token=sk-topsecret-123` →
  `token=[REDACTED]`；四份文件全文检索无原始账户/手机/邮箱/密钥。
- 演练 `3/3` 通过，六类红线代码全部命中；时间线含 start/三步/finish。
- `--live`：本机无 `xtquant.xttrader`，输出 5 条 QMT 前置条件，退出码 2。

## 限制

- 真实报备提交、券商审核与交易所确认均为人工步骤，系统不代提交、不落库账户明文。
- 材料中的服务器地址默认取本机主机名，资金/券商/联系人等需人工补全；
  脱敏版不能直接作为券商要求的最终表格，需在安全渠道补全。
- 高频档位只做提示与标记，未生成测试报告、应急方案等附加附件。
- 演练为本地仿真；未在真实 QMT/PTrade 账户上验证断线与撤单路径。
- 报告与材料为本地文件，未接入电子签章、附件管理或报备系统 API。
