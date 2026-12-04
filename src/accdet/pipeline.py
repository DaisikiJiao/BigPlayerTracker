"""单币检测流程。只使用评估日（含）之前的数据，防止未来函数。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pandas as pd
import numpy as np

from .config import AppConfig
from .features.activity import detect_activity
from .features.common import has_flow, net_flow
from .features.concentration import concentration_change, detect_concentration
from .features.consolidation import detect_consolidation
from .features.distribution import detect_distribution
from .features.flow import detect_flow
from .features.position import detect_position
from .features.washout import detect_washout
from .features.structure import detect_structure
from .models import DetectionResult, Signal, Stage, Verdict
from .scoring import decide

MIN_BARS = 30  # 少于此数量的日线无法做任何判断


def default_as_of() -> date:
    return datetime.now(timezone.utc).date() - timedelta(days=1)


def detect(symbol: str, provider, cfg: AppConfig, as_of: date | None = None, holder_provider=None) -> DetectionResult:
    as_of = as_of or default_as_of()
    notes: list[str] = []
    start = as_of - timedelta(days=cfg.position.lookback_days + cfg.data.history_buffer_days)
    df = provider.get_ohlcv(symbol, "1d", start, as_of)
    df = df[(df["ts"] >= pd.Timestamp(start)) & (df["ts"] <= pd.Timestamp(as_of))]
    df = df.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)

    def empty(note: str) -> DetectionResult:
        return DetectionResult(symbol, as_of, Verdict.NONE, Stage.NONE, 0.0, None, data_notes=notes + [note])

    if len(df) < MIN_BARS:
        return empty(f"日线数据不足（{len(df)} 根 < {MIN_BARS}），未评估")
    required = df[["open", "high", "low", "close", "quote_volume", "volume"]]
    if (not np.isfinite(required.to_numpy()).all() or (required < 0).any().any()
            or (df[["open", "high", "low", "close"]] <= 0).any().any()
            or (df["high"] < df[["open", "close", "low"]].max(axis=1)).any()
            or (df["low"] > df[["open", "close", "high"]].min(axis=1)).any()):
        return empty("量价数据无效（缺值、非正价格或 OHLC 次序错误），未评估")
    notes.append("主动买卖差 = 2×taker_buy_quote − quote_volume；不代表资金进出或庄家净买入")
    if "taker_buy_quote" not in df:
        df["taker_buy_quote"] = np.nan
    valid_taker = df["taker_buy_quote"].between(0, df["quote_volume"]) & (df["quote_volume"] > 0)
    df.loc[~valid_taker, "taker_buy_quote"] = np.nan
    recent = df.tail(30)
    quality_reasons = []
    if df["ts"].iloc[-1].date() != as_of:
        quality_reasons.append("末根日线未到评估日")
    if (recent["ts"].diff().dropna() != pd.Timedelta(days=1)).any():
        quality_reasons.append("最近30日日线有缺口")
    if float(recent["quote_volume"].median()) < cfg.universe.min_quote_volume_24h:
        quality_reasons.append("最近30日成交额中位数低于流动性下限")
    if (recent["quote_volume"] > 0).mean() < 0.9 or recent["close"].nunique() < 3:
        quality_reasons.append("近期成交或价格变化不足")
    if float(recent["high"].max() / recent["low"].min() - 1) < cfg.universe.min_range_pct:
        quality_reasons.append("近30日波动过低，不适用吸筹形态模型")
    if symbol.split("/")[0].upper() in cfg.universe.exclude_bases:
        quality_reasons.append("该资产在排除名单中")
    sig_quality = Signal("data_quality", not quality_reasons,
                         value={"reasons": quality_reasons, "last_bar": df["ts"].iloc[-1].date().isoformat(),
                                "median_quote_volume_30d": float(recent["quote_volume"].median())})
    notes.extend(quality_reasons)

    try:
        mcap = provider.get_market_cap(symbol) if as_of == default_as_of() else None
    except Exception as e:  # noqa: BLE001
        mcap = None
        notes.append(f"市值获取失败：{e}")
    if mcap is None:
        notes.append("市值未知或为历史评估：市值加分未生效，不影响主动买卖差判定")

    net = net_flow(df)
    holders = None
    hp = holder_provider if holder_provider is not None else (provider if hasattr(provider, "get_holder_snapshots") else None)
    if hp is not None:
        try:
            holders = hp.get_holder_snapshots(symbol, start, as_of)
            holders = holders[holders["date"] <= pd.Timestamp(as_of)] if len(holders) else None
        except Exception as e:  # noqa: BLE001
            notes.append(f"持仓数据获取失败：{e}")

    sig_pos = detect_position(df, cfg.position)
    sig_cons = detect_consolidation(df, cfg.consolidation)
    sig_flow = detect_flow(df, net, cfg.flow, mcap)
    if sig_flow.passed is None:
        notes.append(sig_flow.note)
    sig_structure, sig_absorption = detect_structure(df, net, sig_cons, cfg.structure)
    sig_wash = detect_washout(df, net, sig_cons.evidence["range_start_idx"], cfg.washout)
    sig_conc = detect_concentration(holders, cfg.concentration)
    conc_ch = concentration_change(holders, cfg.concentration.compare_days) if holders is not None else None
    sig_dist = detect_distribution(df, net, sig_pos.value["robust_high_N"], sig_pos.value["robust_low_N"],
                                   sig_pos.value["robust_percentile"], conc_ch[1] if conc_ch else None, cfg.distribution)
    sig_act = detect_activity(df, mcap, cfg.activity)
    if sig_conc.passed is None:
        notes.append("集中度未评估（无持仓数据），其权重已按比例分配给其余因子")
    if sig_pos.value["short_history"]:
        notes.append("上市不足回看期，R1 使用上市以来数据")

    signals: dict[str, Signal] = {s.name: s for s in
                                  (sig_pos, sig_cons, sig_flow, sig_wash, sig_conc, sig_dist, sig_act,
                                   sig_structure, sig_absorption, sig_quality)}

    # 持续天数表示可见形态长度，不能从滚动买卖差一直向历史追溯。
    duration = None
    if sig_cons.passed:
        duration = sig_cons.value["days"]
    elif sig_structure.passed:
        duration = cfg.structure.recent_days

    verdict, stage, score, gates, contrib = decide(signals, duration, cfg)
    flags = _futures_flags(symbol, provider, df, as_of, notes)
    if verdict == Verdict.ACCUMULATING and duration is not None and duration >= cfg.stage.late_min:
        flags.append("长期平台：形态持续时间不代表即将上涨")
    if sig_structure.value["breaking_down"]:
        flags.append("近期仍在破位下跌，等待止跌")
    if sig_structure.value["overextended"]:
        flags.append("短期涨幅过大，避免把拉升阶段当作吸筹")
    if sig_structure.value["breakout"]:
        flags.append("平台初步突破，需观察回踩")
    if sig_dist.passed:
        flags.extend(sig_dist.value["reasons"])

    return DetectionResult(
        symbol=symbol, as_of=as_of, verdict=verdict, stage=stage, score=score,
        duration_days=duration,
        signals=signals, gates=gates, flags=flags, data_notes=notes + getattr(provider, "notes", []),
        market_cap=mcap, last_close=float(df["close"].iloc[-1]),
        level=signals["assessment"].value["level"],
        context={"df": df, "net": net, "holders": holders, "contrib": contrib},
    )


def _futures_flags(symbol, provider, df: pd.DataFrame, as_of: date, notes: list[str]) -> list[str]:
    try:
        listed = provider.get_futures_listing_date(symbol)
    except Exception as e:  # noqa: BLE001
        notes.append(f"合约上线日获取失败：{e}")
        return []
    if not listed or listed > as_of:
        return []
    after = df[df["ts"] >= pd.Timestamp(listed)]
    if after.empty:
        return [f"已上 Binance 合约（{listed.isoformat()}）"]
    since = "以来" if pd.Timestamp(listed) >= df["ts"].iloc[0] else f"（数据窗口自 {after['ts'].iloc[0].date()} 起）"
    p0 = float(after["close"].iloc[0])
    chg = float(after["close"].iloc[-1]) / p0 - 1
    mdd = float((after["close"] / after["close"].cummax() - 1).min())
    return [f"合约上线({listed.isoformat()}){since}涨跌 {chg:+.0%}，最大回撤 {mdd:.0%}"]
