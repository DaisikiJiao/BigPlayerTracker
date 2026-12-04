"""行为回归：放宽旧门槛，同时覆盖阴跌、无量、缺数据、前视和缓存误用。"""
from datetime import date, timedelta
import json

import numpy as np
import pandas as pd
import pytest

from accdet.config import AppConfig
from accdet.models import Verdict
from accdet.pipeline import detect
from accdet.providers.mock_provider import MockProvider
from accdet.scanner import scan

END = date(2026, 11, 18)
SYM = "TEST/USDT"


def passive_provider():
    p = MockProvider({SYM: "accumulation"}, END)
    df = p.data[SYM]
    df["quote_volume"] = 500_000.0
    df["volume"] = df["quote_volume"] / df["close"]
    df["taker_buy_quote"] = df["quote_volume"] * 0.48
    df["high"] = df[["open", "close"]].max(axis=1) * 1.005
    df["low"] = df[["open", "close"]].min(axis=1) * 0.95
    return p


def evaluate(p, cfg=None):
    return detect(SYM, p, cfg or AppConfig(), as_of=END)


def rebuild_ohlc(df):
    df["open"] = df["close"].shift().fillna(df["close"])
    df["high"] = df[["open", "close"]].max(axis=1) * 1.01
    df["low"] = df[["open", "close"]].min(axis=1) * 0.99


def test_passive_buying_can_be_candidate_despite_negative_taker_delta():
    r = evaluate(passive_provider())
    assert r.signals["net_inflow"].value["cum_net_30d_usd"] < 0
    assert r.signals["net_inflow"].passed is False
    assert "passive_absorption" in r.signals["absorption"].value["hit"]
    assert r.verdict == Verdict.ACCUMULATING
    assert r.level == "candidate"  # 一种承接家族不升级为强证据


def test_small_absolute_buying_is_not_rejected_by_million_dollar_gate():
    p = passive_provider()
    p.data[SYM]["taker_buy_quote"] = p.data[SYM]["quote_volume"] * 0.515
    r = evaluate(p)
    assert 0 < r.signals["net_inflow"].value["cum_net_30d_usd"] < 1e6
    assert r.verdict == Verdict.ACCUMULATING


def test_volume_scale_does_not_change_signal():
    p = passive_provider()
    small = evaluate(p)
    p.data[SYM][["volume", "quote_volume", "taker_buy_quote"]] *= 100
    large = evaluate(p)
    assert small.score == pytest.approx(large.score)
    assert small.verdict == large.verdict


def test_falling_knife_with_buying_is_rejected():
    p = passive_provider()
    df = p.data[SYM]
    df.loc[df.index[-30:], "close"] = np.linspace(0.30, 0.17, 30)
    rebuild_ohlc(df)
    df["taker_buy_quote"] = df["quote_volume"] * 0.58
    r = evaluate(p)
    assert r.signals["structure"].value["breaking_down"]
    assert r.verdict not in (Verdict.ACCUMULATING, Verdict.WATCHING)


def test_monotonic_slow_decline_is_not_a_box():
    p = passive_provider()
    df = p.data[SYM]
    df["close"] = np.geomspace(1.0, 0.3, len(df))
    rebuild_ohlc(df)
    r = evaluate(p)
    assert not r.signals["consolidation"].passed
    assert r.verdict != Verdict.ACCUMULATING


@pytest.mark.parametrize("kind", ["illiquid", "flat", "stale", "gap", "invalid_price"])
def test_bad_data_cannot_be_promoted(kind):
    p = passive_provider()
    df = p.data[SYM]
    if kind == "illiquid":
        df[["volume", "quote_volume", "taker_buy_quote"]] *= 0.001
    elif kind == "flat":
        df.loc[df.index[-30:], "close"] = 0.3
        rebuild_ohlc(df)
    elif kind == "stale":
        p.data[SYM] = df.iloc[:-1]
    elif kind == "gap":
        p.data[SYM] = df.drop(df.index[-5])
    elif kind == "invalid_price":
        df.loc[df.index[-1], "close"] = np.nan
    r = evaluate(p)
    assert r.verdict not in (Verdict.ACCUMULATING, Verdict.WATCHING)
    assert r.data_notes


def test_pegged_price_pattern_is_not_an_accumulation_setup():
    p = passive_provider()
    df = p.data[SYM]
    df["close"] = 1 + np.resize([0.0001, -0.0001, 0], len(df))
    df["open"] = df["close"]
    df["high"], df["low"] = df["close"] + 0.0002, df["close"] - 0.0002
    r = evaluate(p)
    assert not r.gates["data_quality"]
    assert r.verdict not in (Verdict.ACCUMULATING, Verdict.WATCHING)


def test_initial_breakout_from_box_can_still_be_detected():
    p = passive_provider()
    df = p.data[SYM]
    df.loc[df.index[-1], "close"] = 0.327
    df.loc[df.index[-1], "high"] = 0.33
    df.loc[df.index[-1], "quote_volume"] *= 2
    df.loc[df.index[-1], "taker_buy_quote"] *= 2
    r = evaluate(p)
    assert r.verdict == Verdict.ACCUMULATING
    assert r.signals["consolidation"].value["breakout"]


def test_random_flat_range_without_demand_does_not_become_candidate():
    p = passive_provider()
    df = p.data[SYM]
    df["close"] = 0.3 + np.resize([0.001, -0.001], len(df))
    df["open"] = df["close"]
    df["high"], df["low"] = df["close"] + 0.005, df["close"] - 0.005
    df["taker_buy_quote"] = df["quote_volume"] * 0.50
    r = evaluate(p)
    assert r.verdict != Verdict.ACCUMULATING
    assert not r.signals["assessment"].value["evidence_families"] or not r.gates["evidence_diversity"]


def test_future_bars_are_clipped_even_if_provider_ignores_dates():
    p = passive_provider()
    before = evaluate(p).to_dict()
    future = p.data[SYM].tail(10).copy()
    future["ts"] = pd.date_range(END + timedelta(days=1), periods=10)
    future[["open", "high", "low", "close"]] *= 20
    p.data[SYM] = pd.concat([p.data[SYM], future], ignore_index=True)
    p.get_ohlcv = lambda *args: p.data[SYM].copy()
    assert evaluate(p).to_dict() == before


def test_out_of_range_taker_is_missing_instead_of_enormous_buying():
    p = passive_provider()
    df = p.data[SYM]
    df.loc[df.index[-30:], "taker_buy_quote"] = df["quote_volume"] * 5
    r = evaluate(p)
    assert r.signals["net_inflow"].passed is None
    assert r.verdict != Verdict.ACCUMULATING
    json.dumps(r.to_dict(), allow_nan=False)


def test_rules_and_config_changes_invalidate_resume(tmp_path):
    p = passive_provider()
    cfg = AppConfig()
    rows, _, errors = scan([SYM], p, cfg, tmp_path, END)
    assert not errors and rows[0]["verdict"] == "accumulating"
    saved = tmp_path / "symbols" / "TEST_USDT.json"
    old = json.loads(saved.read_text(encoding="utf-8"))
    old["model_version"] = "1.0"
    old["score"] = 999
    saved.write_text(json.dumps(old), encoding="utf-8")
    rerun, _, _ = scan([SYM], p, cfg, tmp_path, END)
    assert rerun[0]["score"] < 100
    cfg.scoring.threshold = 99
    cfg.scoring.strong_threshold = 99
    changed, _, _ = scan([SYM], p, cfg, tmp_path, END)
    assert changed[0]["verdict"] != "accumulating"
    assert changed[0]["scan_fingerprint"] != rows[0]["scan_fingerprint"]


def test_removed_symbols_and_demoted_charts_do_not_leave_stale_outputs(tmp_path):
    p = passive_provider()
    other = "OTHER/USDT"
    p.data[other] = p.data[SYM].copy()
    cfg = AppConfig()
    scan([SYM, other], p, cfg, tmp_path, END)
    assert (tmp_path / "symbols" / "OTHER_USDT.json").exists()
    cfg.scoring.threshold = cfg.scoring.strong_threshold = 99
    rows, charts, _ = scan([SYM], p, cfg, tmp_path, END)
    assert rows[0]["verdict"] == "watching"
    assert not charts
    assert not (tmp_path / "symbols" / "OTHER_USDT.json").exists()
    assert not list((tmp_path / "charts").glob("*.png"))
