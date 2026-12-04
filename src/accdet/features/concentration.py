"""R6 现货筹码集中度。CEX 交易对通常没有持仓数据，此时返回未评估。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import ConcentrationCfg
from ..models import Signal


def concentration_change(h: pd.DataFrame, compare_days: int) -> tuple[float, float] | None:
    """返回 (斜率 pp/日, 较 compare_days 前变化 pp)。"""
    if h is None or len(h) < 2:
        return None
    h = h.dropna(subset=["top10_pct"]).sort_values("date")
    if len(h) < 2:
        return None
    x = (h["date"] - h["date"].iloc[0]).dt.days.to_numpy(dtype=float)
    y = h["top10_pct"].to_numpy(dtype=float)
    slope = float(np.polyfit(x, y, 1)[0]) if x[-1] > 0 else 0.0
    ref_day = h["date"].iloc[-1] - pd.Timedelta(days=compare_days)
    past = h[h["date"] <= ref_day]
    ref = float(past["top10_pct"].iloc[-1]) if len(past) else float(y[0])
    return slope, float(y[-1] - ref)


def detect_concentration(holders: pd.DataFrame | None, cfg: ConcentrationCfg) -> Signal:
    ch = concentration_change(holders, cfg.compare_days) if holders is not None else None
    if ch is None:
        return Signal("concentration", passed=None, score=0.0, value={}, note="没有持仓数据，集中度未评估")
    slope, rise = ch
    if slope >= 0 and rise >= cfg.min_rise_pp:
        passed, score = True, 1.0
    elif rise >= -cfg.tolerance_pp:
        passed, score = True, (cfg.flat_score if slope >= 0 else cfg.partial_score)
    else:
        passed, score = False, 0.0
    return Signal("concentration", passed=passed, score=score,
                  value={"slope_pp_per_day": slope, "change_pp": rise,
                         "top10_pct": float(holders["top10_pct"].iloc[-1])})
