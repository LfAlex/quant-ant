# 75: 周线重采样与三重滤网因子

**What to build:** 固定规则把日线重采样为周线（周结束日=该周最后一个交易日；短周按实际交易日；停牌周并入下一周），实现：
- `weekly_hist_pos`：周线 MACD HIST>0（12/26/9，EMA 初始为 SMA）；
- `weekly_ma30_above`：周收盘 > MA30 周；
- `ema13_dev_pct`：日线收盘相对 EMA13 的偏离 %；
- `day_rsi_below_50`：日线 RSI14<50 标志（复用 `wilder_rsi`）。
供 S30 三重滤网与 G1 组合使用。

**Blocked by:** 73

**Status:** done

- [x] 周线重采样规则写死并有测试（跨月、短周、停牌周）
- [x] 周线 MACD/MA30 与手工样例逐位一致
- [x] 因子在周五/非周五信号日均无未来函数（断言只用已收口周）
- [x] 注册并 dry-run 输出非空
