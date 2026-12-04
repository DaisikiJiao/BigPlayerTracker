"""合成数据，测试不联网。每个 symbol 对应一个场景：
accumulation / washout / distribution / uptrend。"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from .base import HOLDER_COLUMNS, empty_ohlcv, normalize_ohlcv


def _ohlc_from_close(close: np.ndarray, rng: np.random.Generator, wick: float = 0.02) -> tuple[np.ndarray, ...]:
    open_ = np.r_[close[0], close[:-1]]
    hi = np.maximum(open_, close) * (1 + rng.uniform(0, wick, len(close)))
    lo = np.minimum(open_, close) * (1 - rng.uniform(0, wick, len(close)))
    return open_, hi, lo


def make_series(kind: str, end: date, days: int = 500, seed: int = 7, box_days: int = 60) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    n = days
    qv = rng.uniform(1.5e6, 2.5e6, n)
    buy_share = np.full(n, 0.5) + rng.normal(0, 0.02, n)

    if kind in ("accumulation", "washout"):
        pre = n - box_days
        slow = np.linspace(1.0, 0.6, pre - 15)
        crash = np.linspace(0.6, 0.3, 16)[1:]
        box = 0.3 + rng.normal(0, 0.006, box_days)
        close = np.r_[slow * (1 + rng.normal(0, 0.01, pre - 15)), crash, box]
        buy_share[:pre] = 0.49 + rng.normal(0, 0.02, pre)
        buy_share[pre:] = 0.57 + rng.normal(0, 0.02, box_days)
        open_, hi, lo = _ohlc_from_close(close, rng)
        if kind == "washout":
            i = n - 25  # 横盘中段的急跌
            close[i - 2: i + 1] = [0.28, 0.26, 0.245]
            close[i + 1: i + 5] = [0.27, 0.29, 0.30, 0.305]
            open_, hi, lo = _ohlc_from_close(close, rng)
            lo[i] = 0.24
            qv[i - 2: i + 1] *= 3.5
            buy_share[i - 2: i + 1] = 0.45
            buy_share[i + 1:] = 0.58
    elif kind == "distribution":
        up = np.linspace(0.3, 1.0, n - 14)
        top = 1.0 - np.linspace(0, 0.08, 14)
        close = np.r_[up * (1 + rng.normal(0, 0.01, n - 14)), top]
        open_, hi, lo = _ohlc_from_close(close, rng)
        j = n - 10
        hi[j] = max(open_[j], close[j]) * 1.12  # 放量长上影
        qv[j] *= 4
        buy_share[n - 14:] = 0.38
    elif kind == "uptrend":
        close = np.linspace(0.2, 1.0, n) * (1 + rng.normal(0, 0.01, n))
        open_, hi, lo = _ohlc_from_close(close, rng)
        buy_share[:] = 0.55
    else:
        raise ValueError(kind)

    ts = pd.date_range(end=pd.Timestamp(end), periods=n, freq="D")
    df = pd.DataFrame({
        "ts": ts, "open": open_, "high": hi, "low": lo, "close": close,
        "volume": qv / close, "quote_volume": qv, "taker_buy_quote": qv * np.clip(buy_share, 0, 1),
    })
    return normalize_ohlcv(df)


class MockProvider:
    def __init__(self, scenarios: dict[str, str], end: date, days: int = 500,
                 market_caps: dict[str, float] | None = None,
                 holders: dict[str, pd.DataFrame] | None = None,
                 futures: dict[str, date] | None = None):
        self.end = end
        self.data = {s: make_series(k, end, days, seed=i + 1) for i, (s, k) in enumerate(scenarios.items())}
        self.market_caps = market_caps or {}
        self.holders = holders or {}
        self.futures = futures or {}

    def get_ohlcv(self, symbol, interval, start, end):
        df = self.data.get(symbol)
        if df is None:
            return empty_ohlcv()
        return df[(df.ts >= pd.Timestamp(start)) & (df.ts <= pd.Timestamp(end))].reset_index(drop=True)

    def get_market_cap(self, symbol):
        return self.market_caps.get(symbol)

    def get_futures_listing_date(self, symbol):
        return self.futures.get(symbol)

    def get_holder_snapshots(self, token, start, end):
        df = self.holders.get(token)
        if df is None:
            return pd.DataFrame(columns=HOLDER_COLUMNS)
        return df[(df.date >= pd.Timestamp(start)) & (df.date <= pd.Timestamp(end))].reset_index(drop=True)


def make_holders(end: date, days: int = 90, start_pct: float = 30.0, end_pct: float = 35.0) -> pd.DataFrame:
    d = pd.date_range(end=pd.Timestamp(end), periods=days, freq="D")
    top10 = np.linspace(start_pct, end_pct, days)
    return pd.DataFrame({"date": d, "top10_pct": top10, "top50_pct": top10 + 15, "holder_count": 1000})

