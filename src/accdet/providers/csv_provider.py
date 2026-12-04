"""读本地 CSV：<dir>/<SYMBOL>.csv（OHLCV），<dir>/<SYMBOL>_holders.csv（持仓快照）。
SYMBOL 中的 "/" 去掉，例如 XXX/USDT -> XXXUSDT.csv。可选 <dir>/meta.json：
{"XXXUSDT": {"market_cap": 1.2e7, "futures_listing_date": "2025-03-01"}}"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pandas as pd

from .base import HOLDER_COLUMNS, empty_ohlcv, normalize_ohlcv


def _key(symbol: str) -> str:
    return symbol.replace("/", "").upper()


class CsvProvider:
    def __init__(self, directory: str | Path):
        self.dir = Path(directory)
        meta = self.dir / "meta.json"
        self.meta = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}

    def get_ohlcv(self, symbol: str, interval: str, start: date, end: date) -> pd.DataFrame:
        p = self.dir / f"{_key(symbol)}.csv"
        if not p.exists():
            p = self.dir / f"{_key(symbol)}_1d.csv"  # 可直接回放 Binance 原始日线缓存
        if not p.exists():
            return empty_ohlcv()
        df = normalize_ohlcv(pd.read_csv(p))
        return df[(df.ts >= pd.Timestamp(start)) & (df.ts <= pd.Timestamp(end))].reset_index(drop=True)

    def get_market_cap(self, symbol: str) -> float | None:
        v = self.meta.get(_key(symbol), {}).get("market_cap")
        return float(v) if v is not None else None

    def get_futures_listing_date(self, symbol: str) -> date | None:
        v = self.meta.get(_key(symbol), {}).get("futures_listing_date")
        return date.fromisoformat(v) if v else None

    def get_holder_snapshots(self, token: str, start: date, end: date) -> pd.DataFrame:
        p = self.dir / f"{_key(token)}_holders.csv"
        if not p.exists():
            return pd.DataFrame(columns=HOLDER_COLUMNS)
        df = pd.read_csv(p)
        df["date"] = pd.to_datetime(df["date"]).dt.normalize()
        return df[(df.date >= pd.Timestamp(start)) & (df.date <= pd.Timestamp(end))].sort_values("date").reset_index(drop=True)
