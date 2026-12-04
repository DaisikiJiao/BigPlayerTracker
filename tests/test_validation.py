from datetime import timedelta

import pandas as pd

from accdet.config import AppConfig
from accdet.validation import evaluate_history
from test_v2 import END, SYM, passive_provider


def test_future_outcomes_cannot_change_historical_decisions(tmp_path):
    p = passive_provider()
    as_of = END - timedelta(days=30)
    original, _ = evaluate_history([SYM], p, AppConfig(), as_of, as_of, tmp_path / "before")
    first = pd.read_csv(original)
    assert len(first) == 1
    assert first.iloc[0].excess_return == 0  # 单币币池基准即自身
    future = p.data[SYM].ts > pd.Timestamp(as_of)
    p.data[SYM].loc[future, ["open", "high", "low", "close"]] *= 10
    updated, report = evaluate_history([SYM], p, AppConfig(), as_of, as_of, tmp_path / "after")
    second = pd.read_csv(updated)
    assert first.iloc[0].score == second.iloc[0].score
    assert first.iloc[0].verdict == second.iloc[0].verdict
    assert first.iloc[0].forward_return != second.iloc[0].forward_return
    assert "幸存者偏差" in report.read_text(encoding="utf-8")
