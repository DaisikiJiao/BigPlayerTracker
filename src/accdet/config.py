"""读取并校验 YAML 配置。所有阈值都来自这里，代码中不写魔法数字。"""
from __future__ import annotations

from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "default.yaml"


class UniverseCfg(BaseModel):
    exchange: str = "binance"
    quote: str = "USDT"
    min_quote_volume_24h: float = 200_000
    max_market_cap: float | None = 1_500_000_000
    max_symbols: int | None = None
    exclude_bases: list[str] = Field(default_factory=lambda: ["USDC", "FDUSD", "TUSD", "DAI", "USDP", "BUSD", "EUR",
        "EURI", "AEUR", "USDE", "XUSD", "USD1", "BFUSD", "RWUSD", "PAXG", "WBTC", "WBETH"])
    min_range_pct: float = Field(0.01, ge=0, lt=1)
    exclude_suffixes: list[str] = Field(default_factory=lambda: ["UP", "DOWN", "BULL", "BEAR"])
    exclude_tags: list[str] = Field(default_factory=lambda: ["bStocks"])


class PositionCfg(BaseModel):
    lookback_days: int = 365
    max_percentile: float = Field(0.50, gt=0, le=1)


class ConsolidationCfg(BaseModel):
    min_days: int = Field(10, ge=5)
    box_max_width: float = Field(0.35, gt=0)
    atr_max_pct: float = Field(0.15, gt=0)
    wick_tolerance: float = 0.15
    score_full_days: int = Field(45, ge=1)
    windows: list[int] = Field(default_factory=lambda: [10, 14, 21, 30, 45, 60, 90, 120])
    max_drift: float = Field(0.15, gt=0)
    max_efficiency: float = Field(0.45, gt=0, le=1)
    breakout_max: float = Field(0.12, gt=0)
    breakout_min: float = Field(0.01, gt=0)


class FlowCfg(BaseModel):
    # v1 参数只为读取旧配置保留；新版金额门槛、正天数、Z 不参与判定。
    min_cum_net_usd: float = 1_000_000
    min_cap_ratio: float = 0.005
    pos_ratio: float = 0.6
    z_threshold: float = 2.0
    cum_window: int = Field(30, ge=7)
    z_short: int = Field(7, ge=3)
    z_long: int = Field(90, ge=14)
    max_price_drop: float = 0.10
    ratio_full: float = Field(0.06, gt=0, le=1)
    improvement_full: float = Field(0.04, gt=0, le=1)
    min_ratio: float = Field(0.015, gt=0, le=1)


class StructureCfg(BaseModel):
    recent_days: int = Field(14, ge=7)
    baseline_days: int = Field(42, ge=14)
    max_drop: float = Field(0.12, gt=0, lt=1)
    max_week_gain: float = Field(0.25, gt=0)
    max_month_gain: float = Field(0.50, gt=0)
    support_tolerance: float = Field(0.04, ge=0, lt=1)
    cmf_min: float = Field(0.08, gt=0, le=1)
    passive_sell_ratio: float = Field(0.005, gt=0, le=1)
    obv_min: float = Field(0.10, gt=0, le=1)
    dry_supply_ratio: float = Field(0.75, gt=0, lt=1)
    max_location: float = Field(0.85, gt=0, le=1)


class WashoutCfg(BaseModel):
    drop_min: float = 0.15
    window_days: int = 3
    vol_mult: float = 2.0
    vol_median_days: int = 30
    recover_ratio: float = 0.6
    recover_days: int = 10
    post_days: int = 7
    pre_window_days: int = 14
    max_event_age: int = Field(45, ge=1)
    min_post_days: int = Field(3, ge=1)


class ConcentrationCfg(BaseModel):
    min_rise_pp: float = 1.0
    tolerance_pp: float = 2.0
    compare_days: int = 30
    flat_score: float = 0.6
    partial_score: float = 0.3


class DistributionCfg(BaseModel):
    outflow_ratio: float = 0.15
    window_days: int = 14
    mid_percentile: float = 0.5
    high_percentile: float = 0.70
    upper_wick_ratio: float = 0.5
    vol_mult: float = 2.0
    vol_median_days: int = 30
    outflow_days: int = 2
    conc_drop_pp: float = 3.0


class ActivityCfg(BaseModel):
    small_cap_usd: float = 100_000_000
    dormant_days: int = 90
    recent_days: int = 7
    spike_mult: float = 3.0


class StageCfg(BaseModel):
    early_max: int = 30
    mid_max: int = 90
    late_min: int = 180


WEIGHT_KEYS = ("flow", "structure", "absorption", "position", "concentration", "washout", "small_cap")


class ScoringCfg(BaseModel):
    threshold: float = Field(58, ge=0, le=100)
    strong_threshold: float = Field(72, ge=0, le=100)
    watch_threshold: float = Field(45, ge=0, le=100)
    min_evidence: int = Field(2, ge=2)
    weights: dict[str, float] = Field(default_factory=lambda: {
        "flow": 20, "structure": 25, "absorption": 25, "position": 10,
        "concentration": 10, "washout": 7, "small_cap": 3,
    })

    @field_validator("weights")
    @classmethod
    def _check_weights(cls, v: dict[str, float]) -> dict[str, float]:
        missing = set(WEIGHT_KEYS) - set(v)
        if missing:
            raise ValueError(f"scoring.weights 缺少新版因子: {sorted(missing)}；请参考 config/default.yaml")
        if set(v) - set(WEIGHT_KEYS):
            raise ValueError(f"scoring.weights 未知因子: {sorted(set(v) - set(WEIGHT_KEYS))}")
        if any(w < 0 for w in v.values()):
            raise ValueError("scoring.weights 不能为负")
        if sum(v.values()) <= 0:
            raise ValueError("scoring.weights 之和必须大于零")
        return v

    @model_validator(mode="after")
    def _check_thresholds(self):
        if not self.watch_threshold <= self.threshold <= self.strong_threshold:
            raise ValueError("评分阈值须满足 watch_threshold <= threshold <= strong_threshold")
        return self


class DataCfg(BaseModel):
    cache_dir: str = "cache"
    history_buffer_days: int = 120
    requests_per_second: float = 8
    workers: int = 8
    timeout_s: float = 20
    retries: int = 3
    coingecko_pages: int = 4


class EmailCfg(BaseModel):
    enabled: bool = True
    subject_prefix: str = "[庄家吸筹扫描]"
    send_when_empty: bool = False
    max_items: int = 30
    attach_charts_top: int = 10
    watchlist_min_score: float = 45


AssetTicker = Annotated[str, Field(pattern=r"^[A-Z0-9]{1,24}$")]


class ChainAssetCfg(BaseModel):
    chain: str = Field(pattern=r"^[a-z0-9]+$")
    address: str = Field(pattern=r"^[A-Za-z0-9:_-]{1,128}$")
    excluded_holders: list[str] = Field(default_factory=list)


class MarketContextCfg(BaseModel):
    enabled: bool = True
    assets: dict[AssetTicker, ChainAssetCfg] = Field(default_factory=dict)
    aliases: dict[AssetTicker, AssetTicker] = Field(default_factory=dict)
    asset_mappings_dir: Path | None = None
    margin_vip_level: int = Field(0, ge=0, le=9)
    flow_baseline_days: int = Field(30, ge=14, le=60)
    flow_max_lag_days: int = Field(1, ge=0, le=7)
    flow_min_balance_fraction: float = Field(0.005, gt=0, lt=1)
    borrow_min_increase_pp: float = Field(1.0, gt=0)
    breakout_forward_pct: float = Field(0.15, gt=0)
    decision_delay_minutes: int = Field(60, ge=0, lt=1440)


class AppConfig(BaseModel):
    universe: UniverseCfg = UniverseCfg()
    position: PositionCfg = PositionCfg()
    consolidation: ConsolidationCfg = ConsolidationCfg()
    flow: FlowCfg = FlowCfg()
    structure: StructureCfg = StructureCfg()
    washout: WashoutCfg = WashoutCfg()
    concentration: ConcentrationCfg = ConcentrationCfg()
    distribution: DistributionCfg = DistributionCfg()
    activity: ActivityCfg = ActivityCfg()
    stage: StageCfg = StageCfg()
    scoring: ScoringCfg = ScoringCfg()
    data: DataCfg = DataCfg()
    email: EmailCfg = EmailCfg()
    market_context: MarketContextCfg = MarketContextCfg()


def load_config(path: str | Path | None = None) -> AppConfig:
    p = Path(path) if path else DEFAULT_CONFIG_PATH
    if not p.exists():
        if path:
            raise FileNotFoundError(p)
        return AppConfig()
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    cfg = AppConfig.model_validate(raw)
    directory = cfg.market_context.asset_mappings_dir or Path("asset_mappings")
    cfg.market_context.asset_mappings_dir = (p.parent / directory).resolve()
    return cfg
