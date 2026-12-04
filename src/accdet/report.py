"""JSON / CSV / Markdown 输出。"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from .market_context import CONTEXT_COLUMNS, CONTEXT_LABELS, context_columns
from .models import STAGE_CN, VERDICT_CN, DetectionResult, Verdict

SUMMARY_FIELDS = ["symbol", "verdict", "level", "stage", "score", "duration_days", "percentile", "box_days",
                  "cum_net_30d_usd", "pos_ratio_30d", "net_ratio", "flow_improvement", "cmf", "atr_ratio",
                  "evidence_families", "failed_checks", "washout", "market_cap", "last_close", "flags", *CONTEXT_COLUMNS]
LEVEL_CN = {"strong": "强证据", "candidate": "候选", "watch": "观察", "none": "未入选", "risk": "出货风险"}
EVIDENCE_CN = {"structure": "止跌/平台", "net_inflow": "主动买盘", "absorption": "量价承接",
               "washout": "洗盘收复", "concentration": "集中度上升"}
HIT_CN = {"passive_absorption": "卖压下收盘守强", "strong_closes": "收盘靠近高位",
          "volume_price_divergence": "成交量方向与价格背离", "supply_drying": "缩量回落、卖压收敛"}
CHECK_CN = {"data_quality": "数据/流动性不足", "not_breaking_down": "尚未止跌",
            "not_overextended": "短期涨幅过大", "not_late_trend": "接近历史高位",
            "no_distribution": "存在派发风险", "price_structure": "平台/止跌证据不足",
            "evidence_diversity": "独立证据不足", "score_threshold": "总分未达候选线",
            "flow_or_holder_coverage": "缺少主动成交或持仓数据"}


def safe_name(symbol: str) -> str:
    return symbol.replace("/", "_")


def write_json(result: DetectionResult | dict, out_dir: Path) -> Path:
    data = result.to_dict() if isinstance(result, DetectionResult) else result
    p = out_dir / "symbols" / f"{safe_name(data['symbol'])}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(p)
    return p


def summary_row(d: dict) -> dict:
    s = d.get("signals", {})
    g = lambda name, key: s.get(name, {}).get("value", {}).get(key)  # noqa: E731
    return {
        "symbol": d["symbol"], "verdict": d["verdict"], "stage": d["stage"], "score": d["score"],
        "level": d.get("level", "none"),
        "duration_days": d["duration_days"], "percentile": g("position", "percentile"),
        "box_days": g("consolidation", "days"), "cum_net_30d_usd": g("net_inflow", "cum_net_30d_usd"),
        "pos_ratio_30d": g("net_inflow", "pos_ratio_30d"), "washout": s.get("washout", {}).get("passed"),
        "net_ratio": g("net_inflow", "net_ratio"), "flow_improvement": g("net_inflow", "improvement"),
        "cmf": g("absorption", "cmf"), "atr_ratio": g("structure", "atr_ratio"),
        "evidence_families": "; ".join(g("assessment", "evidence_families") or []),
        "failed_checks": "; ".join(g("assessment", "failed_checks") or []),
        "market_cap": d.get("market_cap"), "last_close": d.get("last_close"), "flags": "; ".join(d.get("flags", [])),
        **context_columns(d.get("market_context", {})),
    }


def write_summary(rows: list[dict], out_dir: Path) -> Path:
    p = out_dir / "summary.csv"
    rows = sorted(rows, key=lambda r: -(r["score"] or 0))
    with p.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        w.writeheader()
        w.writerows(rows)
    return p


def fmt_usd(v) -> str:
    if v is None:
        return "-"
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:.2f}B"
    if a >= 1e6:
        return f"{v / 1e6:.2f}M"
    if a >= 1e3:
        return f"{v / 1e3:.1f}K"
    return f"{v:.0f}"


def explain(d: dict) -> str:
    """一句话证据。"""
    s = d["signals"]
    parts = []
    pos = s.get("position", {}).get("value", {})
    if pos:
        parts.append(f"价格分位 {pos.get('percentile', 0):.0%}")
    cons = s.get("consolidation", {}).get("value", {})
    if cons.get("days"):
        parts.append(f"横盘 {cons['days']} 天")
    fl = s.get("net_inflow", {}).get("value", {})
    if fl:
        parts.append(f"30日主动买卖差 {fmt_usd(fl.get('cum_net_30d_usd'))}（成交额占比 {fl.get('net_ratio', 0):+.1%}）")
        parts.append(f"近7日相对基线改善 {fl.get('improvement', 0):+.1%}")
    absorption = s.get("absorption", {}).get("value", {})
    parts.extend(HIT_CN.get(h, h) for h in absorption.get("hit", []))
    if s.get("washout", {}).get("passed"):
        parts.append(f"洗盘 -{s['washout']['value']['drop']:.0%} 后收复")
    if d.get("market_context", {}).get("pre_breakout_watch"):
        parts.append("平台期交易所异常净流出")
    return "，".join(parts)


def write_markdown(dicts: list[dict], out_dir: Path, title: str, extra_notes: list[str] | None = None) -> Path:
    hits = [d for d in dicts if d["verdict"] == Verdict.ACCUMULATING.value]
    dist = [d for d in dicts if d["verdict"] == Verdict.DISTRIBUTION_RISK.value]
    watch = [d for d in dicts if d["verdict"] == Verdict.WATCHING.value]
    lines = [f"# {title}", "", f"扫描 {len(dicts)} 个币种，疑似吸筹 {len(hits)} 个，观察 {len(watch)} 个，疑似出货 {len(dist)} 个。",
             "", "v2 多维证据评分；分数不代表概率。持续天数是平台或止跌窗口长度，不是已证实的庄家建仓时长。", ""]
    for heading, group in (("疑似吸筹", hits), ("观察名单", watch), ("出货风险", dist)):
        if not group:
            continue
        lines += [f"## {heading}", "", "| 币种 | 等级 | 得分 | 形态天数 | 证据 | 标记 |", "| --- | --- | --- | --- | --- | --- |"]
        for d in sorted(group, key=lambda x: -x["score"]):
            missing = d.get("signals", {}).get("assessment", {}).get("value", {}).get("failed_checks", [])
            flags = d['flags'] + [CHECK_CN.get(k, k) for k in missing]
            lines.append(f"| {d['symbol']} | {LEVEL_CN.get(d.get('level'), '-')} | {d['score']:.1f} | {d['duration_days'] or '-'} | "
                         f"{explain(d)} | {'; '.join(flags)} |")
        lines.append("")
    contexts = [d for d in dicts if d.get("market_context")]
    if contexts:
        lines += ["## 启动前观察", ""]
        counts = []
        for key, label in CONTEXT_LABELS.items():
            mapped = [d["market_context"][key] for d in contexts if key in d["market_context"]]
            evaluated = sum(data["status"] == "已评估" for data in mapped)
            counts.append(f"{label} {evaluated}/{len(contexts)} 个可评估")
        lines += [" · ".join(counts), ""]
        alerts = []
        for d in sorted(contexts, key=lambda d: -d["score"]):
            c = d["market_context"]
            flow, holder = c.get("exchange_flow", {}), c.get("holder_concentration", {})
            margin = c.get("margin_borrow", {})
            if not (holder.get("increased") or flow.get("unusual") or margin.get("unusual")):
                continue
            net, balance = flow.get("net_outflow_7d_tokens"), flow.get("balance_change_7d_pct")
            share = holder.get("change_30d_pp")
            cells = [d["symbol"], "平台期异常净流出" if c.get("pre_breakout_watch") else "数据异常",
                     f"{net:,.2f}" if net is not None else "—", f"{balance:+.2f}%" if balance is not None else "—",
                     f"{share:+.2f} 个百分点" if share is not None else "—",
                     "是" if margin.get("unusual") else "—"]
            alerts.append("| " + " | ".join(cells) + " |")
        if alerts:
            lines += ["| 币种 | 观察 | 7 日交易所净流出（代币） | 交易所余额变化 | 前十大占比变化 | 杠杆借币异常 |",
                      "| --- | --- | --- | --- | --- | --- |", *alerts]
        else:
            lines.append("本次没有触发异常观察。")
        lines += ["", "来源、缺数原因、单位和时间见逐币 JSON。净流出和借贷异常均为观察项。", ""]
    if extra_notes:
        lines += ["## 数据说明", ""] + [f"- {n}" for n in extra_notes] + [""]
    lines += ["> 仅供研究，不构成投资建议。阈值为经验假设，需回测校准。"]
    p = out_dir / "report.md"
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def STAGE_CN_STR(stage: str) -> str:  # noqa: N802
    return {k.value: v for k, v in STAGE_CN.items()}.get(stage, stage)


def VERDICT_CN_STR(verdict: str) -> str:  # noqa: N802
    return {k.value: v for k, v in VERDICT_CN.items()}.get(verdict, verdict)
