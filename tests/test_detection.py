from datetime import date, timedelta

import pandas as pd
import pytest

from accdet.config import AppConfig, load_config
from accdet.models import Stage, Verdict
from accdet.pipeline import detect
from accdet.providers.mock_provider import MockProvider, make_holders

END = date(2026, 11, 18)


@pytest.fixture(scope="module")
def cfg():
    return load_config()


@pytest.fixture(scope="module")
def provider():
    return MockProvider(
        {"ACC/USDT": "accumulation", "WASH/USDT": "washout", "DIST/USDT": "distribution", "UP/USDT": "uptrend"},
        END, market_caps={"ACC/USDT": 5e7, "WASH/USDT": 5e7},
    )


def test_config_file_matches_defaults(cfg):
    assert cfg.scoring.threshold == AppConfig().scoring.threshold
    assert set(cfg.scoring.weights) >= {"flow", "structure", "absorption", "position"}


def test_bottom_consolidation_with_inflow_is_accumulation(provider, cfg):
    r = detect("ACC/USDT", provider, cfg, as_of=END)
    assert r.verdict == Verdict.ACCUMULATING
    assert r.stage == Stage.MID
    assert all(r.gates.values())
    assert r.score >= cfg.scoring.threshold


def test_high_volume_outflow_is_distribution(provider, cfg):
    r = detect("DIST/USDT", provider, cfg, as_of=END)
    assert r.verdict == Verdict.DISTRIBUTION_RISK
    assert r.stage == Stage.DISTRIBUTION
    assert r.signals["distribution"].value["reasons"]


def test_washout_detected_and_contributes(provider, cfg):
    acc = detect("ACC/USDT", provider, cfg, as_of=END)
    wash = detect("WASH/USDT", provider, cfg, as_of=END)
    assert wash.signals["washout"].passed
    assert not acc.signals["washout"].passed
    assert wash.context["contrib"]["washout"] > 0
    assert wash.verdict == Verdict.ACCUMULATING


def test_uptrend_fails_position(provider, cfg):
    r = detect("UP/USDT", provider, cfg, as_of=END)
    assert r.signals["position"].passed is False
    assert r.verdict == Verdict.NONE


def test_missing_holders_redistributes_weight(provider, cfg):
    r = detect("ACC/USDT", provider, cfg, as_of=END)
    assert r.signals["concentration"].passed is None
    contrib = r.context["contrib"]
    assert "concentration" not in contrib
    assert any("集中度未评估" in n for n in r.data_notes)


def test_holders_rising_concentration_passes(cfg):
    p = MockProvider({"ACC/USDT": "accumulation"}, END, market_caps={"ACC/USDT": 5e7},
                     holders={"ACC/USDT": make_holders(END, start_pct=30, end_pct=35)})
    r = detect("ACC/USDT", p, cfg, as_of=END)
    assert r.signals["concentration"].passed is True
    assert r.signals["concentration"].score == 1.0


def test_holders_falling_concentration_vetoes(cfg):
    p = MockProvider({"ACC/USDT": "accumulation"}, END, market_caps={"ACC/USDT": 5e7},
                     holders={"ACC/USDT": make_holders(END, start_pct=40, end_pct=30)})
    r = detect("ACC/USDT", p, cfg, as_of=END)
    assert r.verdict == Verdict.DISTRIBUTION_RISK


def test_no_lookahead(provider, cfg):
    """截断评估日之后的数据，结果必须与完整数据一致。"""
    as_of = END - timedelta(days=20)
    full = detect("WASH/USDT", provider, cfg, as_of=as_of)

    class Truncated:
        def __init__(self, inner):
            self.inner = inner

        def get_ohlcv(self, s, i, start, end):
            df = self.inner.get_ohlcv(s, i, start, end)
            return df[df.ts <= pd.Timestamp(as_of)]

        def __getattr__(self, name):
            return getattr(self.inner, name)

    cut = detect("WASH/USDT", Truncated(provider), cfg, as_of=as_of)
    assert full.to_dict() == cut.to_dict()


def test_insufficient_data_does_not_crash(cfg):
    p = MockProvider({}, END)
    r = detect("NONE/USDT", p, cfg, as_of=END)
    assert r.verdict == Verdict.NONE
    assert r.data_notes


def test_missing_taker_data_not_silently_judged(provider, cfg):
    class NoTaker:
        def get_ohlcv(self, s, i, start, end):
            df = provider.get_ohlcv(s, i, start, end).copy()
            df["taker_buy_quote"] = float("nan")
            return df

        def __getattr__(self, name):
            return getattr(provider, name)

    r = detect("ACC/USDT", NoTaker(), cfg, as_of=END)
    assert r.verdict == Verdict.WATCHING
    assert r.level == "watch"
    assert r.signals["net_inflow"].passed is None
    assert any("taker" in n for n in r.data_notes)


def test_futures_flag(cfg):
    p = MockProvider({"ACC/USDT": "accumulation"}, END, futures={"ACC/USDT": END - timedelta(days=200)})
    r = detect("ACC/USDT", p, cfg, as_of=END)
    assert any("合约上线" in f for f in r.flags)
