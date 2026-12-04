from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any

import numpy as np

MODEL_VERSION = "2.0"


class Stage(str, Enum):
    EARLY = "early"
    MID = "mid"
    LONG = "long"
    NONE = "none"
    DISTRIBUTION = "distribution"


STAGE_CN = {
    Stage.EARLY: "早期",
    Stage.MID: "中期",
    Stage.LONG: "长期",
    Stage.NONE: "未吸筹",
    Stage.DISTRIBUTION: "疑似出货",
}


class Verdict(str, Enum):
    ACCUMULATING = "accumulating"
    WATCHING = "watching"
    NONE = "none"
    DISTRIBUTION_RISK = "distribution_risk"


VERDICT_CN = {
    Verdict.ACCUMULATING: "疑似吸筹",
    Verdict.WATCHING: "吸筹观察",
    Verdict.NONE: "未识别到吸筹",
    Verdict.DISTRIBUTION_RISK: "疑似出货",
}


@dataclass
class Signal:
    name: str
    passed: bool | None          # None = 未评估（缺数据）
    score: float = 0.0           # 0-1
    value: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"passed": self.passed, "score": round(float(self.score), 4), "value": _clean(self.value)}
        if self.evidence:
            d["evidence"] = _clean(self.evidence)
        if self.note:
            d["note"] = self.note
        return d


@dataclass
class DetectionResult:
    symbol: str
    as_of: date
    verdict: Verdict
    stage: Stage
    score: float
    duration_days: int | None
    signals: dict[str, Signal] = field(default_factory=dict)
    gates: dict[str, bool] = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)
    data_notes: list[str] = field(default_factory=list)
    market_cap: float | None = None
    last_close: float | None = None
    level: str = "none"
    # 证据图需要的数据，不序列化
    context: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_version": MODEL_VERSION,
            "level": self.level,
            "symbol": self.symbol,
            "as_of": self.as_of.isoformat(),
            "verdict": self.verdict.value,
            "stage": self.stage.value,
            "score": round(float(self.score), 2),
            "duration_days": self.duration_days,
            "market_cap": self.market_cap,
            "last_close": self.last_close,
            "gates": self.gates,
            "signals": {k: s.to_dict() for k, s in self.signals.items()},
            "flags": self.flags,
            "data_notes": self.data_notes,
        }


def _clean(obj: Any) -> Any:
    """把 numpy / pandas 类型转为可 JSON 序列化的 Python 类型。"""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return None if math.isnan(f) or math.isinf(f) else round(f, 6)
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return obj
