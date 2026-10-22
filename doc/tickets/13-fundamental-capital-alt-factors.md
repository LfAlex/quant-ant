# 13: 基本面/资金/另类因子 ×7

**What to build:** 实现 7 个因子：pe_ttm（EP 口径 = -1/pe_ttm）、roe_ttm、profit_yoy（三者全部 PIT 取数，无前视）、margin_change_5d（两融余额 5 日变化）、main_net_flow_5d（主力净流入/流通市值；东财口径仅近 100 日，元数据标注、历史区间输出 NaN、不进历史回测）、limit_up_status（涨停状态机：首板/连板高度/炸板）、lhb_net（龙虎榜净买额/流通市值；无榜日为 NaN 而非 0）。规格：详细设计 §6.2（含 F4 资金因子降权决策）。

**Blocked by:** 08 另类与状态数据；12 量价技术因子

**Status:** ready-for-agent

- [ ] 7 因子注册可算，黄金值测试通过
- [ ] PIT 无前视：构造"财报公告前一日"查询，取到的是上一期财报（断言）
- [ ] main_net_flow_5d 元数据标注数据窗口限制，历史区间输出 NaN
- [ ] limit_up_status 状态机覆盖首板/连板高度/炸板
- [ ] lhb_net 无榜日为 NaN 而非 0（有测试）
