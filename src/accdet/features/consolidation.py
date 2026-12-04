"""多窗口平台：箱体、方向效率和漂移共同判断，允许刚离开平台的初始突破。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import ConsolidationCfg
from ..models import Signal
from .common import clip01, day_str


def atr_pct(df: pd.DataFrame) -> np.ndarray:
    h, l, c = (df[k].to_numpy() for k in ("high", "low", "close"))
    prev = np.r_[c[0], c[:-1]]
    tr = np.maximum.reduce([h - l, np.abs(h - prev), np.abs(l - prev)])
    return tr / c


def detect_consolidation(df: pd.DataFrame, cfg: ConsolidationCfg) -> Signal:
    c = df["close"].to_numpy()
    atrp = atr_pct(df)
    n = len(df)
    candidates = []
    for offset in range(4):
        end = n - offset
        for k in sorted(set([cfg.min_days, *cfg.windows])):
            if k < cfg.min_days or k > end:
                continue
            start = end - k
            part = c[start:end]
            lo, hi = np.quantile(part, [0.1, 0.9])
            width = float((hi - lo) / np.median(part))
            changes = np.diff(np.log(part))
            drift = float(part[-1] / part[0] - 1)
            travel = float(np.abs(changes).sum())
            efficiency = abs(float(changes.sum())) / travel if travel > 0 else 0.0
            a = float(np.mean(atrp[start:end]))
            if width > cfg.box_max_width or abs(drift) > cfg.max_drift or efficiency > cfg.max_efficiency:
                continue
            if a > cfg.atr_max_pct or c[-1] < lo * (1 - cfg.wick_tolerance):
                continue
            breakout = offset > 0
            if breakout:
                base_vol = float(df["quote_volume"].iloc[start:end].median())
                recent_vol = float(df["quote_volume"].iloc[end:].mean())
                if not (hi * (1 + cfg.breakout_min) < c[-1] <= hi * (1 + cfg.breakout_max) and c[-1] > c[end - 1]
                        and recent_vol >= base_vol * 1.2):
                    continue
            elif c[-1] > hi * (1 + cfg.breakout_max):
                continue
            days = int((df["ts"].iloc[end - 1] - df["ts"].iloc[start]).days) + 1
            score = (0.35 * clip01(1 - width / cfg.box_max_width)
                     + 0.30 * clip01(1 - efficiency / cfg.max_efficiency)
                     + 0.35 * clip01(days / cfg.score_full_days))
            candidates.append((score, days, start, end, float(lo), float(hi), width, a, drift, efficiency, breakout))
    if not candidates:
        return Signal("consolidation", False, value={"days": 0}, evidence={"range_start_idx": n - 1})
    score, days, start, end, lo, hi, width, a, drift, efficiency, breakout = max(candidates)
    return Signal("consolidation", True, score,
                  value={"days": days, "box_low": lo, "box_high": hi, "box_width": width,
                         "atr_pct": a, "drift": drift, "efficiency": efficiency,
                         "breakout": breakout, "range_start": day_str(df["ts"].iloc[start]),
                         "range_end": day_str(df["ts"].iloc[end - 1])},
                  evidence={"range_start_idx": start})
