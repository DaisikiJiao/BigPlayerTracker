"""USDT 永续合约扫描。使用同一 UTC 四小时收盘边界。"""
import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from .providers.binance_provider import FUTURES_API
from .features.concentration import detect_concentration
from .market_context import MarketContext, context_columns

HOUR = 3_600_000
BAR = 4 * HOUR
_BUILD_CANDIDATE = "偏多建仓候选"
_HOLDER_CONFIRMED = "偏多候选（链上佐证）"
_HOLDER_DIVERGENCE = "链上分歧观察"
_CANDIDATE_STATUSES = {_BUILD_CANDIDATE, _HOLDER_CONFIRMED, _HOLDER_DIVERGENCE}
log = logging.getLogger(__name__)


def assess(bars, interest, funding, cutoff, holder_change=None):
    """cutoff 为首根未收盘 K 线开盘时间（毫秒）。"""
    prices = {int(b[0]): b for b in bars}
    oi = {int(p["timestamp"]): float(p["sumOpenInterest"]) for p in interest}
    required = range(cutoff - 7 * BAR, cutoff, BAR)
    if any(t not in prices for t in required) or any(t not in oi for t in (cutoff - 6 * BAR, cutoff)):
        return {"status": "数据不足", "reason": "缺少对齐的合约K线或OI快照"}
    window = [prices[t] for t in required]
    close = [float(b[4]) for b in window]
    volume = [float(b[7]) for b in window[1:]]
    buy = [float(b[10]) for b in window[1:]]
    oi0, oi1 = oi[cutoff - 6 * BAR], oi[cutoff]
    if (not all(math.isfinite(x) and x > 0 for x in close + volume + [oi0, oi1])
            or not all(0 <= b <= v for b, v in zip(buy, volume))):
        return {"status": "数据不足", "reason": "价格、成交量或OI无效"}
    change = close[-1] / close[0] - 1
    growth = oi1 / oi0 - 1
    delta = 2 * sum(buy) / sum(volume) - 1
    rates = [float(f["fundingRate"]) for f in funding if cutoff - 24 * HOUR < int(f["fundingTime"]) <= cutoff]
    cost = sum(rates) if rates and all(map(math.isfinite, rates)) else None
    if cost is None:
        status = "数据不足"
    elif growth >= 0.05 and cost > 0.001:
        status = "多头拥挤观察"
    elif growth >= 0.05 and change < -0.05 and delta < 0:
        status = "增仓下跌"
    elif growth >= 0.05 and -0.03 <= change <= 0.08 and delta >= 0.015:
        status = _BUILD_CANDIDATE
    elif growth <= -0.05 and change >= 0.03:
        status = "减仓反弹"
    else:
        status = "未触发"
    if holder_change is not None and status == _BUILD_CANDIDATE:
        if holder_change <= -3:
            status = _HOLDER_DIVERGENCE
        elif holder_change >= 1:
            status = _HOLDER_CONFIRMED
    return dict(status=status, price_change_24h=change, oi_change_24h=growth,
                taker_delta_ratio=delta, funding_sum_24h=cost, holder_change_pp=holder_change)


def scan_perpetuals(provider, out, symbols=None, limit=None, holders=None):
    get = provider._get
    log.info("读取 Binance 永续合约列表")
    info = get(FUTURES_API + "/fapi/v1/exchangeInfo")
    universe = sorted(s["symbol"] for s in info["symbols"] if s["contractType"] == "PERPETUAL"
                      and s["quoteAsset"] == "USDT" and s["status"] == "TRADING"
                      and s.get("underlyingType", "COIN") == "COIN")
    if symbols:
        missing = set(symbols) - set(universe)
        if missing:
            raise ValueError(f"未找到交易中的 USDT 加密永续合约 {sorted(missing)}")
        universe = list(dict.fromkeys(symbols))
    cutoff = int(datetime.now(timezone.utc).timestamp() * 1000) // BAR * BAR
    stamp = datetime.fromtimestamp(cutoff / 1000, timezone.utc)
    day = stamp.date() - timedelta(days=1)
    universe = universe[:limit]
    total = len(universe)
    log.info("开始扫描 %d 个合约，收盘时间 %s，读取 K 线、持仓量和资金费率", total, stamp.isoformat())
    rows = []
    for i, symbol in enumerate(universe, 1):
        progress = f"合约进度 {i}/{total}（{i / total:.1%}）"
        params = {"symbol": symbol}
        try:
            bars = get(FUTURES_API + "/fapi/v1/klines", dict(params, interval="4h", limit=8, endTime=cutoff-1))
            oi = get(FUTURES_API + "/futures/data/openInterestHist", dict(params, period="4h", limit=9, endTime=cutoff))
            funding = get(FUTURES_API + "/fapi/v1/fundingRate", dict(params, startTime=cutoff-24*HOUR+1, endTime=cutoff))
            change = None
            if holders:
                snapshots = holders.get_holder_snapshots(symbol, day-timedelta(days=45), day)
                if len(snapshots) and snapshots.date.max().date() >= day-timedelta(days=2):
                    reference = snapshots.date.max() - pd.Timedelta(days=provider.cfg.concentration.compare_days)
                    if (snapshots.date <= reference).any():
                        change = detect_concentration(snapshots, provider.cfg.concentration).value.get("change_pp")
            row = assess(bars, oi, funding, cutoff, change)
        except (RuntimeError, ValueError, KeyError, IndexError, OSError) as exc:
            row = {"status": "读取失败", "reason": str(exc)}
        if row["status"] == "读取失败":
            log.warning("%s %s｜%s：%s", progress, symbol, row["status"], row["reason"])
        else:
            log.info("%s %s｜%s", progress, symbol, row["status"])
        rows.append(dict(symbol=symbol, cutoff_utc=stamp.isoformat(), **row))
    if provider.cfg.market_context.enabled:
        candidates = [row for row in rows if row["status"] in _CANDIDATE_STATUSES]
        log.info("永续交叉验证：%d 个建仓候选 / %d 个已扫描合约", len(candidates), len(rows))
        empty_context = context_columns({})
        for row in rows:
            row.update(empty_context)
        if candidates:
            with MarketContext(provider.cfg, live=True) as context:
                for row in candidates:
                    row.update(context_columns(context.assess(row["symbol"], day)))
    path = Path(out) / stamp.strftime("%Y-%m-%d_%H00") / "summary.csv"
    log.info("写入合约汇总 %s", path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(path, index=False, encoding="utf-8-sig")
    return rows, path
