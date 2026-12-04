"""独立证据家族评分、风险约束与分层。分数不是吸筹概率。"""
from __future__ import annotations

from .config import AppConfig
from .models import Signal, Stage, Verdict

FACTOR_SIGNAL = {"flow": "net_inflow", "structure": "structure", "absorption": "absorption",
                 "position": "position", "concentration": "concentration", "washout": "washout",
                 "small_cap": "small_cap"}


def weighted_score(signals: dict[str, Signal], duration_days: int | None, cfg: AppConfig) -> tuple[float, dict]:
    weights = {k: v for k, v in cfg.scoring.weights.items()
               if signals.get(FACTOR_SIGNAL[k]) is not None and signals[FACTOR_SIGNAL[k]].passed is not None}
    total = sum(weights.values())
    if total <= 0:
        return 0.0, {}
    contrib = {k: 100 * w / total * signals[FACTOR_SIGNAL[k]].score for k, w in weights.items()}
    return sum(contrib.values()), contrib


def stage_of(duration_days: int | None, cfg: AppConfig) -> Stage:
    if duration_days is None:
        return Stage.NONE
    if duration_days < cfg.stage.early_max:
        return Stage.EARLY
    return Stage.MID if duration_days < cfg.stage.mid_max else Stage.LONG


def decide(signals: dict[str, Signal], duration_days: int | None, cfg: AppConfig):
    structure = signals["structure"]
    families = [key for key in ("structure", "net_inflow", "absorption", "washout", "concentration")
                if signals[key].passed and (key != "concentration"
                                           or signals[key].value.get("change_pp", 0) >= cfg.concentration.min_rise_pp)]
    demand = [k for k in families if k != "structure"]
    gates = {
        "data_quality": bool(signals["data_quality"].passed),
        "not_breaking_down": not structure.value["breaking_down"],
        "not_overextended": not structure.value["overextended"],
        "not_late_trend": (signals["position"].value["robust_percentile"] <= cfg.structure.max_location
                           or structure.value["breakout"]),
        "no_distribution": not bool(signals["distribution"].passed),
        "price_structure": bool(structure.passed),
        "evidence_diversity": len(families) >= cfg.scoring.min_evidence and bool(demand),
    }
    score, contrib = weighted_score(signals, duration_days, cfg)
    coverage = signals["net_inflow"].passed is not None or "concentration" in families
    gates["score_threshold"] = score >= cfg.scoring.threshold
    gates["flow_or_holder_coverage"] = coverage
    if not gates["no_distribution"]:
        verdict, stage, level = Verdict.DISTRIBUTION_RISK, Stage.DISTRIBUTION, "risk"
    elif all(gates.values()):
        verdict, stage = Verdict.ACCUMULATING, stage_of(duration_days, cfg)
        level = "strong" if score >= cfg.scoring.strong_threshold and len(demand) >= 2 else "candidate"
    elif (all(gates[k] for k in ("data_quality", "not_breaking_down", "not_overextended", "no_distribution"))
          and gates["not_late_trend"] and score >= cfg.scoring.watch_threshold and families):
        verdict, stage, level = Verdict.WATCHING, stage_of(duration_days, cfg), "watch"
    else:
        verdict, stage, level = Verdict.NONE, Stage.NONE, "none"
    signals["assessment"] = Signal("assessment", verdict == Verdict.ACCUMULATING,
                                    value={"level": level, "evidence_families": families,
                                           "failed_checks": [k for k, v in gates.items() if not v],
                                           "flow_or_holders_available": coverage,
                                           "contributions": contrib})
    return verdict, stage, score, gates, contrib
