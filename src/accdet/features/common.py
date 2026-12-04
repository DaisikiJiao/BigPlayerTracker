from __future__ import annotations

import numpy as np
import pandas as pd


def clip01(x: float) -> float:
    if x is None or not np.isfinite(x):
        return 0.0
    return float(min(1.0, max(0.0, x)))


def net_flow(df: pd.DataFrame) -> pd.Series:
    """每日净主动买入额（USD）：2 * taker_buy_quote - quote_volume。"""
    return 2 * df["taker_buy_quote"] - df["quote_volume"]


def has_flow(df: pd.DataFrame) -> bool:
    if not len(df) or "taker_buy_quote" not in df:
        return False
    buy, volume = df["taker_buy_quote"], df["quote_volume"]
    valid = buy.notna() & (buy >= 0) & (buy <= volume) & (volume > 0)
    return bool(valid.mean() >= 0.9)


def lookback(df: pd.DataFrame, days: int) -> pd.DataFrame:
    """评估日（df 最后一行）往前 days 天的数据。"""
    if df.empty:
        return df
    cutoff = df["ts"].iloc[-1] - pd.Timedelta(days=days - 1)
    return df[df["ts"] >= cutoff]


def day_str(ts) -> str:
    return pd.Timestamp(ts).date().isoformat()
