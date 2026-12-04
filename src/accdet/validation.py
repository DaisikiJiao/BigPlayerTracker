"""固定币池的时间截面回放。是信号诊断，不是包含成交成本的交易策略回测。"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from .config import AppConfig
from .market_context import MarketContext, decision_cutoff, price_setup
from .models import MODEL_VERSION, Verdict
from .pipeline import detect
from .report import LEVEL_CN

log = logging.getLogger(__name__)


class _HistoricalProvider:
    def __init__(self, frames):
        self.frames = frames

    def get_ohlcv(self, symbol, interval, start, end):
        df = self.frames[symbol]
        return df[(df.ts >= pd.Timestamp(start)) & (df.ts <= pd.Timestamp(end))].copy().reset_index(drop=True)

    def get_market_cap(self, symbol):
        return None  # 不把今天的市值倒灌给历史截面

    def get_futures_listing_date(self, symbol):
        return None


def evaluate_history(symbols: list[str], provider, cfg: AppConfig, start: date, end: date,
                     out_dir: Path, step_days: int = 14, horizon_days: int = 14) -> tuple[Path, Path]:
    if step_days < 1 or horizon_days < 1 or end < start:
        raise ValueError("日期范围、步长和持有观察期必须有效")
    unique_symbols = dict.fromkeys(symbols)
    log.info("加载 %d 个交易对的历史日线", len(unique_symbols))
    first_entry_offset = 2 if cfg.market_context.decision_delay_minutes else 1
    frames = {s: provider.get_ohlcv(s, "1d", start - timedelta(
        days=cfg.position.lookback_days + cfg.data.history_buffer_days),
        end + timedelta(days=horizon_days + first_entry_offset - 1))
              for s in unique_symbols}
    historical = _HistoricalProvider(frames)
    market = MarketContext(cfg)
    rows = []
    skipped = 0
    dates = pd.date_range(start, end, freq=f"{step_days}D")
    log.info("开始评估 %d 个历史截面，日期范围 %s 至 %s", len(dates), start, end)
    for i, stamp in enumerate(dates, 1):
        as_of = stamp.date()
        target = stamp + pd.Timedelta(days=horizon_days)
        daily = []
        for symbol, df in frames.items():
            future = df.loc[df.ts == target, "close"]
            current = df.loc[df.ts == stamp, "close"]
            if future.empty or current.empty or current.iloc[0] <= 0:
                skipped += 1
                continue
            r = detect(symbol, historical, cfg, as_of)
            quality = r.signals.get("data_quality")
            if not quality or not quality.passed:
                skipped += 1
                continue
            observation = {"as_of": as_of.isoformat(), "symbol": symbol, "level": r.level,
                           "verdict": r.verdict.value, "score": round(r.score, 2),
                           "forward_return": float(future.iloc[0] / current.iloc[0] - 1)}
            if cfg.market_context.enabled and r.verdict == Verdict.ACCUMULATING:
                setup = price_setup(r.to_dict())
                context = market.assess(symbol, as_of, cfg.universe.quote, price_setup=setup)
                observation.update(_context_observation(context, cfg, df, stamp, first_entry_offset, horizon_days, setup))
            daily.append(observation)
        benchmark = sum(d["forward_return"] for d in daily) / len(daily) if daily else 0.0
        for d in daily:
            d["universe_return"] = benchmark
            d["excess_return"] = d["forward_return"] - benchmark
        rows.extend(daily)
        log.info("历史截面进度 %d/%d（%.1f%%） %s｜本期有效 %d 个，跳过 %d 个",
                 i, len(dates), 100 * i / len(dates), as_of, len(daily), len(frames) - len(daily))
    columns = ["as_of", "symbol", "level", "verdict", "score", "forward_return", "universe_return", "excess_return"]
    if cfg.market_context.enabled:
        columns += ["decision_at_utc", *CONTEXT_GROUPS, "context_forward_return", "context_breakout_reached"]
    results = pd.DataFrame(rows, columns=columns)
    log.info("写入历史诊断结果，输出目录 %s", out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "observations.csv"
    results.to_csv(csv_path, index=False, encoding="utf-8-sig")
    lines = [f"# v{MODEL_VERSION} 历史截面诊断", "",
             f"评估期 {start} 至 {end}，每 {step_days} 天一个截面，观察未来 {horizon_days} 天。",
             f"固定币池 {len(frames)} 个；有效币种截面 {len(rows)} 个；数据不足或不适用跳过 {skipped} 个。", "",
             "| 等级 | 样本数 | 平均涨跌 | 中位涨跌 | 上涨占比 | 相对同日币池平均超额 |",
             "| --- | --- | --- | --- | --- | --- |"]
    for level in ("strong", "candidate", "watch", "none", "risk"):
        group = results[results.level == level]
        if group.empty:
            continue
        ret = group.forward_return
        lines.append(f"| {LEVEL_CN[level]} | {len(group)} | {ret.mean():+.2%} | {ret.median():+.2%} | "
                     f"{(ret > 0).mean():.1%} | {group.excess_return.mean():+.2%} |")
    if cfg.market_context.enabled:
        lines.extend(_context_diagnostics(results, cfg, first_entry_offset, horizon_days))
    lines += ["", "限制：", "",
              "- 固定币池来自当前扫描，存在幸存者偏差，不是历史全市场。",
              "- 每次识别只读取评估日及之前日线；未来收盘价仅用于事后诊断，历史市值加分关闭。",
              "- 上涨占比不是识别庄家的准确率；无法从公开日线验证庄家身份。",
              "- 不包含手续费、滑点、买卖规则；重叠观察期和重复币种样本不独立。",
              "- 这是参数未经优化的样本内诊断，不能作为盈利能力证明。", ""]
    report = out_dir / "validation.md"
    report.write_text("\n".join(lines), encoding="utf-8")
    return csv_path, report


CONTEXT_GROUPS = {
    "pre_breakout_watch": "平台叠加交易所异常净流出",
    "holder_increase": "前十大持仓占比上升",
    "margin_borrow_unusual": "Binance 杠杆借币利率偏高",
}


def _context_observation(context, cfg, df, stamp, entry_offset, horizon_days, setup) -> dict:
    observation = {
        "pre_breakout_watch": context.get("pre_breakout_watch") if setup else None,
        "holder_increase": context.get("holder_concentration", {}).get("increased"),
        "margin_borrow_unusual": context.get("margin_borrow", {}).get("unusual"),
    }
    evaluation = {"decision_at_utc": decision_cutoff(stamp.date(), cfg.market_context).isoformat(), **observation}
    if all(value is None for value in observation.values()):
        return evaluation
    entry = stamp + pd.Timedelta(days=entry_offset)
    target = entry + pd.Timedelta(days=horizon_days - 1)
    future = df.loc[df.ts.between(entry, target)].sort_values("ts")
    if list(future.ts) != list(pd.date_range(entry, target)) or future.iloc[0].open <= 0:
        return evaluation
    first_open = future.iloc[0].open
    evaluation["context_forward_return"] = float(future.iloc[-1].close / first_open - 1)
    evaluation["context_breakout_reached"] = float(future.high.max() / first_open - 1) >= cfg.market_context.breakout_forward_pct
    return evaluation


def _context_diagnostics(results: pd.DataFrame, cfg: AppConfig, entry_offset: int, horizon: int) -> list[str]:
    lines = ["", "## 启动前信号对照", "",
             f"评估时点为 UTC 日线收盘后 {cfg.market_context.decision_delay_minutes} 分钟。"
             f"从评估日后第 {entry_offset} 天开盘起，观察 {horizon} 根完整 UTC 日线，"
             f"记录区间收盘收益和最高价是否触及开盘价上方 {cfg.market_context.breakout_forward_pct:.0%}。",
             "仅对当时的建仓候选进行交叉验证。每组在同一评估日、同一候选等级内比较触发与未触发的资产，各组等权。平台净流出对照进一步要求平台条件成立。",
             "", "| 信号 | 触发 / 未触发样本 | 可配对组数 | 收盘收益差 | 触达比例差 |",
             "| --- | --- | --- | --- | --- |"]
    for key, label in CONTEXT_GROUPS.items():
        covered = results[results[key].notna() & results.context_forward_return.notna()]
        triggered = covered[key].eq(True)
        differences = []
        for _, group in covered.groupby(["as_of", "level"]):
            positive = group[key].eq(True)
            if not positive.any() or positive.all():
                continue
            columns = ["context_forward_return", "context_breakout_reached"]
            differences.append(group.loc[positive, columns].mean() - group.loc[~positive, columns].mean())
        effect = pd.DataFrame(differences).mean()
        stats = (f"{effect.context_forward_return:+.2%} | {effect.context_breakout_reached * 100:+.2f} 个百分点"
                 if differences else "— | —")
        lines.append(f"| {label} | {triggered.sum()} / {(~triggered).sum()} | {len(differences)} | {stats} |")
    lines += ["", "归档按实际采集时间筛选。缺数据或基线不足的样本不会被当成未触发。"]
    return lines
