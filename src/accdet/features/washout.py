"""R4 洗盘：急跌放量 → 快速收复 → 收复后净流入为正。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import WashoutCfg
from ..models import Signal
from .common import day_str


def detect_washout(df: pd.DataFrame, net: pd.Series, range_start_idx: int, cfg: WashoutCfg) -> Signal:
    h, l, c = df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy()
    qv, nf = df["quote_volume"].to_numpy(), net.to_numpy()
    n = len(df)
    start = max(cfg.window_days, range_start_idx - cfg.pre_window_days, n - cfg.max_event_age)
    events = []
    for i in range(start, n):
        ref_high = h[i - cfg.window_days:i].max()
        drop = 1 - l[i] / ref_high
        if drop < cfg.drop_min:
            continue
        ev_lo = i - cfg.window_days + 1
        base = qv[max(0, ev_lo - cfg.vol_median_days):ev_lo]
        if len(base) == 0:
            continue
        med = float(np.median(base))
        ev_vol = float(qv[ev_lo:i + 1].max())
        if med <= 0 or ev_vol < cfg.vol_mult * med:
            continue
        target = l[i] + cfg.recover_ratio * (ref_high - l[i])
        rec = next((j for j in range(i + 1, min(n, i + 1 + cfg.recover_days)) if c[j] >= target), None)
        if rec is None:
            continue
        post = nf[rec + 1:rec + 1 + cfg.post_days]
        if len(post) < cfg.min_post_days or not np.isfinite(post).all() or post.sum() <= 0:
            continue
        events.append({
            "low_date": day_str(df["ts"].iloc[i]), "recover_date": day_str(df["ts"].iloc[rec]),
            "drop": float(drop), "recovered": float((c[rec] - l[i]) / (ref_high - l[i])),
            "vol_mult": ev_vol / med, "post_net_usd": float(post.sum()), "post_days": int(len(post)),
            "low_idx": i,
        })
    if not events:
        return Signal("washout", passed=False, score=0.0, value={})
    best = max(events, key=lambda e: e["drop"])
    return Signal("washout", passed=True, score=1.0,
                  value={k: v for k, v in best.items() if k != "low_idx"},
                  evidence={"events": events})
