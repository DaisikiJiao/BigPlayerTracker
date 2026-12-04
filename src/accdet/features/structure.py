"""止跌结构与承接证据。只用已收盘量价，不推断交易者身份。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import StructureCfg
from ..models import Signal
from .common import clip01
from .consolidation import atr_pct


def detect_structure(df: pd.DataFrame, net: pd.Series, consolidation: Signal,
                     cfg: StructureCfg) -> tuple[Signal, Signal]:
    w = cfg.recent_days
    recent = df.tail(w)
    c, qv = df["close"], df["quote_volume"]
    returns = c.pct_change()

    def change(days):
        return float(c.iloc[-1] / c.iloc[-min(len(c), days + 1)] - 1)

    r7, r14, r30 = change(7), change(w), change(30)
    atr = atr_pct(df)
    baseline = atr[-(w + cfg.baseline_days):-w]
    contraction = float(np.mean(atr[-w:]) / np.mean(baseline)) if len(baseline) and np.mean(baseline) > 0 else 1.0
    prev_low = float(df["low"].iloc[-(w + 7):-7].min())
    current_low = float(df["low"].tail(7).min())
    holds = current_low >= prev_low * (1 - cfg.support_tolerance)
    breaking = r14 < -cfg.max_drop or (not holds and r7 < -cfg.max_drop / 2)
    extended = r7 > cfg.max_week_gain or r30 > cfg.max_month_gain
    stable = not breaking and holds and r14 >= -cfg.max_drop / 2
    contraction_score = clip01((1.2 - contraction) / 0.6)
    stability = clip01(1 - max(0, -r14) / cfg.max_drop) * float(holds)
    score = max(consolidation.score, 0.55 * stability + 0.45 * contraction_score)
    setup = bool(consolidation.passed or (stable and contraction <= 0.9))
    if breaking or extended:
        score *= 0.25
    structure = Signal("structure", setup and not breaking and not extended, clip01(score),
                       value={"return_7d": r7, "return_14d": r14, "return_30d": r30,
                              "atr_ratio": contraction, "support_holds": bool(holds),
                              "breaking_down": bool(breaking), "overextended": bool(extended),
                              "breakout": bool(consolidation.value.get("breakout")),
                              "window_days": w})

    spread = (recent["high"] - recent["low"]).replace(0, np.nan)
    clv = ((recent["close"] - recent["low"]) / spread).fillna(0.5)
    volume = float(recent["quote_volume"].sum())
    cmf = float(((2 * clv - 1) * recent["quote_volume"]).sum() / volume) if volume > 0 else 0.0
    recent_net = net.reindex(recent.index)
    selling = recent_net < 0
    sell_days = int(selling.sum())
    sell_clv = float(clv[selling].median()) if sell_days else 0.5
    flow_volume = float(recent.loc[recent_net.notna(), "quote_volume"].sum())
    net_ratio = float(recent_net.sum() / flow_volume) if flow_volume > 0 else 0.0
    signed_volume = np.sign(returns.tail(30)) * qv.tail(30)
    obv_ratio = float(signed_volume.sum() / qv.tail(30).sum()) if qv.tail(30).sum() > 0 else 0.0
    recent_returns = returns.tail(w)
    down = recent.loc[recent_returns < 0, "quote_volume"]
    up = recent.loc[recent_returns > 0, "quote_volume"]
    supply_ratio = float(down.mean() / up.mean()) if len(down) >= 3 and len(up) >= 3 and up.mean() > 0 else 1.0
    context_ok = stable and r30 <= cfg.max_month_gain and not extended
    hits = []
    passive = (sell_days >= 3 and -0.20 <= net_ratio <= -cfg.passive_sell_ratio and sell_clv >= 0.55)
    if context_ok and passive:
        hits.append("passive_absorption")
    if context_ok and cmf >= cfg.cmf_min:
        hits.append("strong_closes")
    if context_ok and obv_ratio >= cfg.obv_min and r30 <= 0.12:
        hits.append("volume_price_divergence")
    if context_ok and supply_ratio <= cfg.dry_supply_ratio and contraction <= 0.85:
        hits.append("supply_drying")
    strength = max(clip01(cmf / (2 * cfg.cmf_min)),
                   clip01(obv_ratio / (2 * cfg.obv_min)) if r30 <= 0.12 else 0.0,
                   clip01((1 - supply_ratio) / (1 - cfg.dry_supply_ratio)) * contraction_score,
                   0.65 + clip01((sell_clv - 0.55) / 0.3) * 0.35 if passive else 0.0)
    if not context_ok:
        strength = 0.0
    absorption = Signal("absorption", bool(hits), strength,
                        value={"cmf": cmf, "obv_ratio": obv_ratio, "sell_close_location": sell_clv,
                               "sell_days": sell_days, "net_ratio": net_ratio,
                               "down_up_volume_ratio": supply_ratio, "hit": hits})
    return structure, absorption
