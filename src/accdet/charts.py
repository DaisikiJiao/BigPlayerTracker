"""证据图（三联图）：K 线+箱体+洗盘；每日净流入+累计；前10持仓占比。"""
from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

from .models import STAGE_CN, VERDICT_CN, DetectionResult, Verdict  # noqa: E402
from .report import LEVEL_CN  # noqa: E402

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "PingFang SC", "Noto Sans CJK SC", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

MIN_DAYS_SHOWN = 90
PAD_DAYS = 30
UP, DOWN, INFLOW, OUTFLOW = "#26a69a", "#ef5350", "#2e7d32", "#c62828"


def render_chart(result: DetectionResult, path: str | Path) -> Path | None:
    ctx = result.context or {}
    df: pd.DataFrame | None = ctx.get("df")
    if df is None or df.empty:
        return None
    net: pd.Series = ctx["net"]
    span = max(MIN_DAYS_SHOWN, (result.duration_days or 0) + PAD_DAYS)
    cut = df["ts"].iloc[-1] - pd.Timedelta(days=span)
    m = df["ts"] >= cut
    d, nf = df[m], net[m]

    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(12, 9), sharex=True,
                                        gridspec_kw={"height_ratios": [3, 2, 1.2]})
    label = VERDICT_CN[result.verdict]
    if result.verdict == Verdict.ACCUMULATING:
        label += f" · {STAGE_CN[result.stage]}（{result.duration_days} 天）"
    title = f"{result.symbol}  {label} · {LEVEL_CN[result.level]}  证据评分 {result.score:.1f}  截至 {result.as_of}"
    fig.suptitle(title, fontsize=13, y=0.98)

    # 1. K 线
    colors = [UP if c >= o else DOWN for o, c in zip(d["open"], d["close"])]
    ax1.vlines(d["ts"], d["low"], d["high"], color=colors, linewidth=0.8)
    ax1.bar(d["ts"], (d["close"] - d["open"]).abs(), bottom=d[["open", "close"]].min(axis=1),
            color=colors, width=0.7)
    cons = result.signals.get("consolidation")
    if cons and cons.passed:
        v = cons.value
        x0 = pd.Timestamp(v["range_start"])
        ax1.fill_between([x0, pd.Timestamp(v["range_end"])], v["box_low"], v["box_high"], color="#1e88e5", alpha=0.12,
                         label=f"横盘箱体 {v['days']} 天")
    wash = result.signals.get("washout")
    if wash and wash.passed:
        for ev in wash.evidence.get("events", []):
            t = pd.Timestamp(ev["low_date"])
            if t >= cut:
                low = float(df.loc[df["ts"] == t, "low"].iloc[0])
                ax1.annotate(f"洗盘 -{ev['drop']:.0%}", (t, low), xytext=(0, -28), textcoords="offset points",
                             ha="center", color="#6a1b9a", arrowprops={"arrowstyle": "->", "color": "#6a1b9a"})
    ax1.set_ylabel("价格")
    ax1.grid(alpha=0.2)
    if ax1.get_legend_handles_labels()[0]:
        ax1.legend(loc="upper left")

    # 2. 净流入
    imbalance = 100 * nf / d["quote_volume"].replace(0, float("nan"))
    ax2.bar(d["ts"], imbalance, color=[INFLOW if x > 0 else OUTFLOW for x in nf], width=0.8)
    ax2.set_ylabel("主动买卖差 / 成交额 (%)")
    ax2b = ax2.twinx()
    ax2b.plot(d["ts"], nf.cumsum() / 1e6, color="#1565c0", linewidth=1.4)
    ax2b.set_ylabel("累计 (百万 USD)", color="#1565c0")
    ax2.axhline(0, color="#999", linewidth=0.6)
    ax2.grid(alpha=0.2)

    # 3. 集中度
    holders = ctx.get("holders")
    if holders is not None and len(holders):
        h = holders[holders["date"] >= cut]
        ax3.plot(h["date"], h["top10_pct"], color="#ef6c00")
        ax3.set_ylabel("前10持仓 %")
    else:
        ax3.bar(d["ts"], d["quote_volume"] / 1e6, color=colors, width=0.8, alpha=0.55)
        ax3.plot(d["ts"], d["quote_volume"].rolling(7).mean() / 1e6, color="#1565c0", label="7日均额")
        ax3.set_ylabel("成交额 (百万 USD)")
        ax3.set_yscale("log")
        ax3.legend(loc="upper left", fontsize=8)
        absorption = result.signals.get("absorption")
        if absorption:
            v = absorption.value
            ax3.text(0.99, 0.94, f"CMF {v['cmf']:+.2f} · 跌/涨日均额 {v['down_up_volume_ratio']:.2f}",
                     transform=ax3.transAxes, ha="right", va="top", fontsize=8)
    ax3.grid(alpha=0.2)
    ax3.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d"))
    fig.autofmt_xdate()
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=110)
    plt.close(fig)
    return path
