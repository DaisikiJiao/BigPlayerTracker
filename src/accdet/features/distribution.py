"""R7 出货检测，命中即一票否决。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import DistributionCfg
from ..models import Signal
from .common import day_str
from .position import percentile_of


def detect_distribution(df: pd.DataFrame, net: pd.Series, hi_n: float, lo_n: float, percentile: float,
                        conc_change_pp: float | None, cfg: DistributionCfg) -> Signal:
    reasons: list[str] = []
    w = cfg.window_days
    qv, nf = df["quote_volume"].to_numpy(), net.to_numpy()
    n = len(df)

    # a) 近 w 日累计净流出占成交额比例高，且价格在上半区
    net_w, qv_w = float(np.nansum(nf[-w:])), float(qv[-w:][np.isfinite(nf[-w:])].sum())
    outflow_ratio = -net_w / qv_w if qv_w > 0 else 0.0
    price_change = float(df["close"].iloc[-1] / df["close"].iloc[-min(n, w + 1)] - 1)
    if outflow_ratio >= cfg.outflow_ratio and percentile >= cfg.mid_percentile and price_change < -0.03:
        reasons.append(f"近{w}日净流出占成交额 {outflow_ratio:.1%}，价格分位 {percentile:.0%}")

    # b) 高位放量长上影，随后连续净流出
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    wick_events = []
    for i in range(max(0, n - w), n - cfg.outflow_days):
        rng = h[i] - l[i]
        if rng <= 0:
            continue
        upper = (h[i] - max(o[i], c[i])) / rng
        base = qv[max(0, i - cfg.vol_median_days):i]
        if len(base) == 0:
            continue
        if (upper >= cfg.upper_wick_ratio and qv[i] >= cfg.vol_mult * float(np.median(base))
                and percentile_of(c[i], hi_n, lo_n) >= cfg.high_percentile
                and (nf[i + 1:i + 1 + cfg.outflow_days] < 0).all()
                and c[-1] < c[i] * 0.97):
            wick_events.append(day_str(df["ts"].iloc[i]))
    if wick_events:
        reasons.append(f"高位放量长上影后连续净流出：{', '.join(wick_events)}")

    # c) 集中度下降
    if conc_change_pp is not None and conc_change_pp <= -cfg.conc_drop_pp:
        reasons.append(f"前10持仓占比较30日前下降 {-conc_change_pp:.1f}pp")

    return Signal("distribution", passed=bool(reasons), score=1.0 if reasons else 0.0,
                  value={"outflow_ratio_14d": outflow_ratio, "reasons": reasons})
