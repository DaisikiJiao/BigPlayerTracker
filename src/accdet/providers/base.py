from __future__ import annotations

from datetime import date
from typing import Protocol

import pandas as pd

OHLCV_COLUMNS = ["ts", "open", "high", "low", "close", "volume", "quote_volume", "taker_buy_quote"]
HOLDER_COLUMNS = ["date", "top10_pct", "top50_pct", "holder_count"]


class MarketDataProvider(Protocol):
    def get_ohlcv(self, symbol: str, interval: str, start: date, end: date) -> pd.DataFrame:
        """列：ts, open, high, low, close, volume, quote_volume, taker_buy_quote（可为 NaN）。
        ts 为日期（UTC 日线开盘日），只返回已收盘的 K 线。"""
        ...

    def get_market_cap(self, symbol: str) -> float | None: ...

    def get_futures_listing_date(self, symbol: str) -> date | None: ...


class HolderDataProvider(Protocol):
    def get_holder_snapshots(self, token: str, start: date, end: date) -> pd.DataFrame:
        """列：date, top10_pct, top50_pct, holder_count（已剔除交易所/池子/锁仓地址）"""
        ...


def empty_ohlcv() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype="float64") for c in OHLCV_COLUMNS}).assign(
        ts=pd.Series(dtype="datetime64[ns]")
    )


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    """统一列、类型、排序，去重。"""
    df = df.copy()
    for c in OHLCV_COLUMNS:
        if c not in df.columns:
            df[c] = float("nan")
    df["ts"] = pd.to_datetime(df["ts"]).dt.tz_localize(None).dt.normalize()
    for c in OHLCV_COLUMNS[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce").astype("float64")
    df = df[OHLCV_COLUMNS].drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True)
    return df
