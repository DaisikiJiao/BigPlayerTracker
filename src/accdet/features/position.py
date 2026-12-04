"""R1 价格处于相对底部。"""
from __future__ import annotations

import pandas as pd

from ..config import PositionCfg
from ..models import Signal
from .common import clip01, day_str, lookback


def detect_position(df: pd.DataFrame, cfg: PositionCfg) -> Signal:
    win = lookback(df, cfg.lookback_days)
    hi, lo, close = float(win["high"].max()), float(win["low"].min()), float(df["close"].iloc[-1])
    pct = (close - lo) / (hi - lo) if hi > lo else 0.0
    short = (df["ts"].iloc[-1] - df["ts"].iloc[0]).days + 1 < cfg.lookback_days
    robust_hi, robust_lo = float(win["high"].quantile(0.95)), float(win["low"].quantile(0.05))
    robust_pct = clip01((close - robust_lo) / (robust_hi - robust_lo)) if robust_hi > robust_lo else 0.5
    passed = robust_pct <= cfg.max_percentile
    return Signal(
        name="position",
        passed=passed,
        score=clip01((1 - robust_pct) / (1 - cfg.max_percentile)),
        value={"percentile": pct, "robust_percentile": robust_pct, "high_N": hi, "low_N": lo,
               "robust_high_N": robust_hi, "robust_low_N": robust_lo,
               "close": close, "short_history": short},
        evidence={"window_start": day_str(win["ts"].iloc[0])},
    )


def percentile_of(price: float, hi: float, lo: float) -> float:
    return (price - lo) / (hi - lo) if hi > lo else 0.0
