"""附：低市值、长期不活跃后突然放量（加分项）。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import ActivityCfg
from ..models import Signal


def detect_activity(df: pd.DataFrame, market_cap: float | None, cfg: ActivityCfg) -> Signal:
    small = market_cap is not None and market_cap <= cfg.small_cap_usd
    qv = df["quote_volume"].to_numpy()
    base = qv[-(cfg.dormant_days + cfg.recent_days):-cfg.recent_days] if len(qv) > cfg.recent_days else np.array([])
    med = float(np.median(base)) if len(base) else 0.0
    recent = float(qv[-cfg.recent_days:].mean()) if len(qv) else 0.0
    spike = recent / med if med > 0 else 0.0
    woke = spike >= cfg.spike_mult
    return Signal("small_cap", passed=small or woke, score=(0.5 * small + 0.5 * woke) if market_cap is not None else float(woke),
                  value={"market_cap": market_cap, "small_cap": small, "volume_spike": spike, "woke_up": woke},
                  note=None if market_cap is not None else "市值未知")
