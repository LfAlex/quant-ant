# 76: 背离因子（MACD 面积 / 量价）

**What to build:** 3 个背离因子：
- `macd_bottom_divergence`：两段同向下跌走势，`L_new<L_old`、`DIF_new>DIF_old`、`S⁻_new/S⁻_old<0.7`，三条件同时成立；
- `macd_top_divergence`：对称（`H_new>H_old`、`DIF_new<DIF_old`、`S⁺ 面积比 <0.8`）；
- `price_low_volume_shrink`：价创新低且成交量较前段高点缩量 >40%。
走势段以已确认摆动点（票 74）或 MACD 零轴穿越划分；同号柱面积只累计同号部分，禁止正负抵消；
信号记在右侧确认日，不回填极值日。

**Blocked by:** 73, 74

**Status:** done

- [x] 3 因子注册可算，面积比/确认日有黄金值测试
- [x] 与缠论背驰因子的口径差异写入 description（本因子不合并包含）
- [x] 假背离样例（DIF 新低）断言为 0
- [x] 真实面板非空（125 只两年半样本中 74 只出现底背离、94 次确认）
