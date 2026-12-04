import pandas as pd
import pytest

from accdet.config import AppConfig
from accdet.market_context import MarketContext
from accdet.perpetuals import BAR, assess, scan_perpetuals


@pytest.mark.parametrize("holder,expected", [(None, "偏多建仓候选"), (2, "偏多候选（链上佐证）"),
                                             (-4, "链上分歧观察")])
def test_perpetual_evidence(holder, expected):
    cutoff = 20 * BAR
    bars = [[t, 100, 101, 99, 100, 1, t+BAR-1, 1000, 1, 1, 520]
            for t in range(cutoff-7*BAR, cutoff, BAR)]
    oi = [{"timestamp": cutoff-6*BAR, "sumOpenInterest": 100},
          {"timestamp": cutoff, "sumOpenInterest": 110}]
    funding = [{"fundingTime": cutoff, "fundingRate": "0.0001"}]
    assert assess(bars, oi, funding, cutoff, holder)["status"] == expected
    assert assess(bars, oi[:-1], funding, cutoff, holder)["status"] == "数据不足"
    funding[0]["fundingRate"] = "0.002"
    assert assess(bars, oi, funding, cutoff, holder)["status"] == "多头拥挤观察"


def test_futures_scan_verifies_only_build_candidates(tmp_path, monkeypatch):
    selected = ["BONKUSDT", "JTOUSDT", "LINKUSDT"]

    class Provider:
        cfg = AppConfig()

        def _get(self, url, params=None):
            if url.endswith("exchangeInfo"):
                return {"symbols": [{"symbol": s, "contractType": "PERPETUAL", "quoteAsset": "USDT", "status": "TRADING"}
                                    for s in selected]}
            if url.endswith("klines"):
                cutoff = params["endTime"] + 1
                return [[t, 100, 101, 99, 100, 1, t + BAR - 1, 1000, 1, 1, 520]
                        for t in range(cutoff - 7 * BAR, cutoff, BAR)]
            cutoff = params["endTime"]
            if url.endswith("openInterestHist"):
                return [{"timestamp": cutoff - 6 * BAR, "sumOpenInterest": 100},
                        {"timestamp": cutoff, "sumOpenInterest": 110}]
            rate = "0.002" if params["symbol"] == "LINKUSDT" else "0.0001"
            return [{"fundingTime": cutoff, "fundingRate": rate}]

    class HolderSnapshots:
        def get_holder_snapshots(self, symbol, start, end):
            shares = [40, 35] if symbol == "JTOUSDT" else [40, 40]
            return pd.DataFrame({"date": pd.to_datetime([start, end]), "top10_pct": shares})

    calls = []

    def assess_context(self, symbol, as_of):
        calls.append(symbol)
        return {"margin_borrow": {"status": "已评估"}}

    monkeypatch.setattr(MarketContext, "assess", assess_context)
    rows, path = scan_perpetuals(Provider(), tmp_path, selected, holders=HolderSnapshots())

    assert calls == ["BONKUSDT", "JTOUSDT"]
    assert [row["status"] for row in rows] == ["偏多建仓候选", "链上分歧观察", "多头拥挤观察"]
    assert pd.read_csv(path)["margin_borrow_status"].notna().sum() == 2
