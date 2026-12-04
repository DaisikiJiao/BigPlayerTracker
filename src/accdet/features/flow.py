"""主动买卖失衡：按成交额归一化，并与不重叠的历史基线比较。不是资金进出。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import FlowCfg
from ..models import Signal
from .common import clip01, day_str, has_flow


def flow_threshold(cfg: FlowCfg, market_cap: float | None) -> float:
    """旧版金额门槛，仅为兼容旧研究保留；新版不参与判定。"""
    return min(cfg.min_cum_net_usd, market_cap * cfg.min_cap_ratio) if market_cap and market_cap > 0 else cfg.min_cum_net_usd


def inflow_start(df: pd.DataFrame, net: pd.Series, window: int) -> int | None:
    roll = net.rolling(window, min_periods=window).sum().to_numpy()
    i = len(roll) - 1
    if i < 0 or not np.isfinite(roll[i]) or roll[i] <= 0:
        return None
    while i > 0 and np.isfinite(roll[i - 1]) and roll[i - 1] > 0:
        i -= 1
    return max(0, i - window + 1)


def detect_flow(df: pd.DataFrame, net: pd.Series, cfg: FlowCfg, market_cap: float | None) -> Signal:
    w = cfg.cum_window
    if not has_flow(df.tail(w)):
        return Signal("net_inflow", None, note="最近窗口缺少有效 taker 数据，主动买卖失衡未评估")
    qv = df["quote_volume"]
    tail = net.tail(w)
    cum = float(tail.sum(min_count=1))
    total = float(qv.tail(w)[tail.notna()].sum())
    ratio = cum / total if total > 0 else 0.0
    pos_ratio = float((tail.dropna() > 0).mean())
    short = net.tail(cfg.z_short)
    short_vol = float(qv.tail(cfg.z_short)[short.notna()].sum())
    short_ratio = float(short.sum()) / short_vol if short_vol > 0 else 0.0
    base = net.iloc[-(cfg.z_long + cfg.z_short):-cfg.z_short]
    base_qv = qv.reindex(base.index)
    base_total = float(base_qv[base.notna()].sum())
    baseline_ratio = float(base.sum()) / base_total if base_total > 0 else 0.0
    daily = (base / base_qv.replace(0, np.nan)).dropna()
    improvement = short_ratio - baseline_ratio
    std = float(daily.std()) if len(daily) >= 14 else 0.0
    z = (short_ratio - float(daily.mean())) / std if std > 0 else 0.0
    direction = clip01(ratio / cfg.ratio_full)
    short_available = has_flow(df.tail(cfg.z_short))
    recent = clip01(short_ratio / cfg.ratio_full) if short_available else 0.0
    improving = clip01(improvement / cfg.improvement_full) if len(daily) >= 14 and short_available else 0.0
    persistence = clip01((pos_ratio - 0.4) / 0.3) if ratio > 0 else 0.0
    score = max(0.65 * direction + 0.35 * persistence, 0.65 * recent + 0.35 * improving,
                0.30 * improving)
    hits = []
    if ratio >= cfg.min_ratio:
        hits.append("sustained_buying")
    if short_available and short_ratio >= cfg.min_ratio and improvement >= cfg.improvement_full / 2 and len(daily) >= 14:
        hits.append("buying_improvement")
    start = inflow_start(df, net, w)
    return Signal("net_inflow", bool(hits), clip01(score),
                  value={"cum_net_30d_usd": cum, "pos_ratio_30d": pos_ratio, "net_ratio": ratio,
                         "recent_ratio": short_ratio, "baseline_ratio": baseline_ratio,
                         "improvement": improvement, "z": z, "hit": hits,
                         "inflow_start": day_str(df["ts"].iloc[start]) if start is not None else None},
                  evidence={"inflow_start_idx": start},
                  note="taker 买卖差仅反映主动成交方向；挂单承接可能呈负值")
