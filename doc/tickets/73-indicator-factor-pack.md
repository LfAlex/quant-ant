# 73: 指标底表因子包（手册 §2—§9）

**What to build:** 新增 12 个日线指标因子，全部只用当日及以前数据：
`ma_spread_5_10_20`（均线张开度 %）、`ma_bull_alignment`（多头排列 0/1）、`bias_20`（乖离率 %）、
`above_ma250` / `ma250_rising`（年线状态）、`atr_pct_14`（Wilder SMMA，ATR/收盘 %）、
`boll_bw_20`（布林带宽，σ 用总体标准差）、`donchian_breakout_20` / `donchian_breakdown_10`（前 N 日通道，不含当日）、
`kv_prev5`（量能放大倍数，前 5 日均量不含当日）、`vwap_dev_pct`（收盘相对当日 VWAP 偏离 %）、`rps_20`（20 日涨幅截面百分位）。
公式与口径以 `doc/design/战法手册落地设计.md` 第三节为准。

**Blocked by:** —

**Status:** done

- [x] 12 个因子注册可算，`func_name` 可导入，`/scripts/bootstrap_factors.py` 幂等
- [x] 黄金值测试：每个因子 ≥2 个手工可复核样本，缺失/停牌输出 NaN 而非 0
- [x] `atr_pct_14` 使用 SMMA（α=1/n，前 n 个观测简单均值作初值），不是 EMA(2/(n+1))
- [x] `donchian_*` / `kv_prev5` 窗口不含当日（有断言）
- [x] 真实面板 dry-run 输出非空；`ruff check` 通过

**执行备注：**
- 趋势类放 `quant/factor/factors/trend.py`，波动/通道类放 `volatility.py`，量能类放 `volume.py`；`rps_20` 放 `rps.py`。
- `vwap_dev_pct` 用未复权 `amount/(volume×100)`（库内 volume 单位为手），与复权价口径分离。
- 这些因子默认 `preprocess=[]`，保留原始阈值语义（3%/8%、0.10/0.12 等）；策略需要排序时在配置里加 `pre`。
