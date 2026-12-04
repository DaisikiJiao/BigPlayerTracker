"""采集和评估币种的外部数据，归档每批数据首次可见的 UTC 时间。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from time import monotonic, sleep

import httpx

from .config import AppConfig, ChainAssetCfg, MarketContextCfg
from .models import Verdict
from .providers import market_context as sources

log = logging.getLogger(__name__)

CONTEXT_FIELDS = {
    "exchange_flow": ("lag_days", "observed_daily", "inflow_24h_tokens", "outflow_24h_tokens", "net_outflow_24h_tokens",
                      "inflow_7d_tokens", "outflow_7d_tokens", "net_outflow_7d_tokens", "exchange_balance_tokens",
                      "balance_change_7d_pct", "net_pct_of_start_balance", "unusual"),
    "holder_concentration": ("top10_pct", "change_30d_pp", "increased"),
    "margin_borrow": ("rate_unit", "daily_rate_pct", "rate_pct", "change_pp", "unusual"),
}
CONTEXT_LABELS = {"exchange_flow": "交易所充提", "holder_concentration": "前十大持仓",
                  "margin_borrow": "Binance 杠杆借币"}
_METADATA_FIELDS = ("source", "status", "date", "observed_at", "collection_error")
_ASSET_FIELDS = ("chain", "token_address")
_MAPPING_FIELDS = ("source", "status", "observed_at", "network", "networks", "method")
_ASSET_CATALOG_AGE = timedelta(days=1)
_SERIES_SOURCES = {"exchange_flow": "Nansen", "holder_concentration": "Nansen", "margin_borrow": "Binance",
                   "asset_catalog": "Binance 资产目录"}
CONTEXT_COLUMNS = ["pre_breakout_watch", *_ASSET_FIELDS, *(f"asset_mapping_{field}" for field in _MAPPING_FIELDS)] + [
    f"{source}_{field}" for source, fields in CONTEXT_FIELDS.items() for field in (*_METADATA_FIELDS, *fields)
]


def context_columns(context: dict) -> dict:
    columns = {key: context.get(key) for key in ("pre_breakout_watch", *_ASSET_FIELDS)}
    mapping = context.get("asset_mapping", {})
    columns.update({f"asset_mapping_{field}": mapping.get(field) for field in _MAPPING_FIELDS})
    for source, fields in CONTEXT_FIELDS.items():
        data = context.get(source, {})
        columns.update({f"{source}_{key}": data.get(key) for key in (*_METADATA_FIELDS, *fields)})
    return columns


def decision_cutoff(as_of: date, cfg: MarketContextCfg) -> datetime:
    return sources.midnight(as_of + timedelta(days=1)) + timedelta(minutes=cfg.decision_delay_minutes)


def _write_json(path: Path, data: dict, *, indent: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".tmp", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(data, file, ensure_ascii=False, allow_nan=False, indent=indent)
            file.write("\n")
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _flow_metrics(rows: list[dict], as_of: date, cfg: MarketContextCfg) -> dict:
    daily = {date.fromisoformat(r["date"]): r for r in rows if date.fromisoformat(r["date"]) <= as_of}
    if not daily:
        return {"status": "无完整充提日数据"}
    latest = max(daily)
    row = daily[latest]
    lag = (as_of - latest).days
    stale = lag > cfg.flow_max_lag_days
    result = {"status": "数据滞后" if stale else "基线不足", "date": latest.isoformat(), "lag_days": lag,
              "observed_daily": len(daily), "inflow_24h_tokens": row["inflow_tokens"],
              "outflow_24h_tokens": row["outflow_tokens"],
              "net_outflow_24h_tokens": row["outflow_tokens"] - row["inflow_tokens"],
              "exchange_balance_tokens": row["balance_tokens"]}
    start = latest - timedelta(days=7)
    window = [daily.get(start + timedelta(days=offset)) for offset in range(1, 8)]
    if any(item is None for item in window) or start not in daily:
        return result
    deposits = sum(r["inflow_tokens"] for r in window)
    withdrawals = sum(r["outflow_tokens"] for r in window)
    net = withdrawals - deposits
    before, after = daily[start]["balance_tokens"], row["balance_tokens"]
    result.update(inflow_7d_tokens=deposits, outflow_7d_tokens=withdrawals, net_outflow_7d_tokens=net)
    if before <= 0:
        return result
    result.update(balance_change_7d_pct=(after / before - 1) * 100, net_pct_of_start_balance=net / before * 100)
    baseline = sorted(r["outflow_tokens"] - r["inflow_tokens"] for day, r in daily.items()
                      if start - timedelta(days=cfg.flow_baseline_days - 1) <= day <= start)
    if len(baseline) < (cfg.flow_baseline_days * 7 + 9) // 10 or stale:
        return result
    result["status"] = "已评估"
    result["unusual"] = (net / before >= cfg.flow_min_balance_fraction and after < before
                         and net / 7 > baseline[int((len(baseline) - 1) * 0.90)]
                         and sum(r["outflow_tokens"] > r["inflow_tokens"] for r in window) >= 4)
    return result


def _borrow_metrics(rows: list[dict], as_of: date, cfg: MarketContextCfg) -> dict:
    daily = {date.fromisoformat(row["date"]): row for row in rows}
    if not daily:
        return {"status": "无借贷数据"}
    latest = max(daily)
    result = {"status": "数据滞后" if latest < as_of else "基线不足", **daily[latest]}
    baseline = [row["rate_pct"] for day, row in daily.items() if latest - timedelta(days=30) <= day < latest]
    if len(baseline) < 14 or latest < as_of:
        return result
    center = median(baseline)
    increase = result["rate_pct"] - center
    result.update(status="已评估", change_pp=increase,
                  unusual=increase >= max(cfg.borrow_min_increase_pp, 3 * median(abs(rate - center) for rate in baseline)))
    return result


def _holder_metrics(rows: list[dict], as_of: date, min_increase: float) -> dict:
    if not rows:
        return {"status": "无持仓快照"}
    # 旧归档的 top10_pct 字段保存的是 Nansen 原始比例。
    shares = [(date.fromisoformat(row["date"]), row.get("top10_fraction", row.get("top10_pct"))) for row in rows]
    latest, current = shares[-1]
    result = {"status": "数据滞后" if latest < as_of else "基线不足",
              "date": latest.isoformat(), "top10_pct": current * 100}
    reference = next((share for day, share in reversed(shares) if 30 <= (latest - day).days <= 37), None)
    if reference is not None and latest >= as_of:
        change = (current - reference) * 100
        result.update(status="已评估", change_30d_pp=change, increased=change >= min_increase)
    return result


class MarketContext:
    def __init__(self, cfg: AppConfig, *, live: bool = False, client: httpx.Client | None = None):
        self.cfg = cfg.market_context
        self.root = Path(cfg.data.cache_dir) / "market_context" / "v1"
        self.live = live
        self.client = client
        self._owned_client = client is None
        self.nansen_key = os.getenv("NANSEN_API_KEY") if live else None
        self.margin_key = os.getenv("BINANCE_MARGIN_API_KEY") if live else None
        self.margin_secret = os.getenv("BINANCE_MARGIN_API_SECRET") if live else None
        self.requests_per_second = cfg.data.requests_per_second
        self.next_request: dict[str, float] = {}
        self.blocked: dict[str, str] = {}
        self.errors: dict[Path, str] = {}
        self.timeout = cfg.data.timeout_s
        self.min_holder_rise = cfg.concentration.min_rise_pp
        self.asset_catalogs: dict[date, tuple[dict, dict]] = {}

    def __enter__(self):
        if self.live and self.client is None and (self.nansen_key or (self.margin_key and self.margin_secret)):
            self.client = httpx.Client(timeout=self.timeout)
        return self

    def __exit__(self, *exc):
        if self._owned_client and self.client is not None:
            self.client.close()

    def _series(self, kind, identity, cutoff, enabled, fetch, *, history=False, refresh_day=None, max_age=None):
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
        path = self.root / kind / fingerprint
        batches = []
        for entry in sorted(path.glob("*.json"), reverse=True):
            try:
                batch = json.loads(entry.read_text(encoding="utf-8"))
                stamp = sources.utc(batch["observed_at"])
                if stamp < cutoff - timedelta(days=45):
                    break
                if stamp <= cutoff and batch["rows"]:
                    batches.append(batch)
                    if not history:
                        break
            except (ValueError, TypeError, KeyError, OSError) as exc:
                log.warning("跳过损坏的采集记录 %s（%s）", entry.name, type(exc).__name__)
        latest = sources.utc(batches[0]["observed_at"]) if batches else None
        fresh = latest is not None and (cutoff - latest < max_age if max_age else latest.date() == cutoff.date())
        if fresh and refresh_day:
            latest_day = max(row["date"] for row in batches[0]["rows"])
            fresh = latest_day >= refresh_day.isoformat() or (cutoff - latest) < timedelta(hours=1)
        server = _SERIES_SOURCES[kind]
        error = None
        if self.live and enabled and not fresh:
            error = self.errors.get(path) or self.blocked.get(server)
            if error is None:
                try:
                    rate = self.requests_per_second
                    if rate > 0:
                        sleep(max(0, self.next_request.get(server, 0) - monotonic()))
                        self.next_request[server] = monotonic() + 1 / rate
                    rows = fetch()
                    if rows:
                        # This UTC timestamp is the time the response was actually received.
                        stamp = datetime.now(timezone.utc)
                        batch = {"observed_at": stamp.isoformat(), "rows": rows}
                        _write_json(path / f"{stamp:%Y%m%dT%H%M%S.%fZ}.json", batch)
                        batches.insert(0, batch)
                    else:
                        error = "接口无可用数据"
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code
                    error = f"HTTP {code}"
                    if code in (401, 402, 403, 418, 429, 451):
                        self.blocked[server] = error
                except (httpx.RequestError, ValueError, TypeError, KeyError, OverflowError, OSError) as exc:
                    error = type(exc).__name__
                    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                        self.blocked[server] = error
                if error:
                    self.errors[path] = error
                    log.warning("%s %s 采集失败：%s", server, kind, error)
        if not batches:
            status = error or ("待配置密钥" if self.live and not enabled else "无归档数据")
            return [], {"source": server, "status": status}
        by_day = {}
        for batch in batches:
            for row in batch["rows"]:
                by_day.setdefault(row["date"], row)
        metadata = {"source": server, "observed_at": batches[0]["observed_at"]}
        if error:
            metadata["collection_error"] = error
        return [by_day[day] for day in sorted(by_day)], metadata

    def _asset_catalog(self, cutoff: datetime) -> tuple[dict, dict]:
        day = cutoff.date()
        if day not in self.asset_catalogs:
            enabled = self.nansen_key and self.margin_key and self.margin_secret

            def fetch():
                assets = sources.binance_asset_catalog(self.client, self.margin_key, self.margin_secret)
                return [{"date": day.isoformat(), "assets": assets}] if assets else []

            rows, metadata = self._series("asset_catalog", ["binance", 2], cutoff, enabled, fetch, max_age=_ASSET_CATALOG_AGE)
            if rows and cutoff - sources.utc(metadata["observed_at"]) < _ASSET_CATALOG_AGE:
                catalog = rows[-1]["assets"]
            else:
                catalog = {}
                if not self.live:
                    previous, archived = self._series("asset_catalog", ["binance"], cutoff, False, fetch)
                    if previous and cutoff - sources.utc(archived["observed_at"]) < _ASSET_CATALOG_AGE:
                        catalog = {token: [{"network": network, "address": address} for network, address in entries]
                                   for token, entries in previous[-1]["assets"].items()}
                        self.asset_catalogs[day] = catalog, archived
                        return catalog, archived
                reason = metadata.get("collection_error") or metadata.get("status")
                if reason == "待配置密钥":
                    reason = "待配置 Nansen 密钥" if not self.nansen_key else "待配置 Binance 只读密钥"
                elif reason == "无归档数据":
                    reason = "无资产网络归档"
                else:
                    reason = f"Binance 资产目录 {reason}" if reason else "Binance 资产目录已过期"
                metadata["status"] = f"待确认：{reason}"
            self.asset_catalogs[day] = catalog, metadata
        return self.asset_catalogs[day]

    def _asset_mapping(self, token: str, cutoff: datetime) -> tuple[ChainAssetCfg | None, dict]:
        asset = self.cfg.assets.get(token)
        if asset:
            return asset, {"source": "配置文件", "status": "已确认"}
        if not token.isascii() or not token.isalnum() or len(token) > 24:
            return None, {"status": "待确认：无有效基础币种代码"}
        directory = self.cfg.asset_mappings_dir
        path = directory / f"asset-{token}.json" if directory else None
        if path and path.exists():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if sources.utc(saved["observed_at"]) <= cutoff:
                    return ChainAssetCfg.model_validate(saved), {key: saved[key] for key in _MAPPING_FIELDS if key in saved}
            except (ValueError, KeyError, TypeError, OSError) as exc:
                log.warning("读取 %s 的资产映射失败：%s", token, type(exc).__name__)
        catalog, metadata = self._asset_catalog(cutoff)
        if not catalog:
            return None, metadata
        asset, selection = sources.resolve_binance_asset(catalog.get(token, []))
        mapping = {**metadata, **selection}
        if asset and self.live and path and not path.exists():
            try:
                _write_json(path, {**asset.model_dump(exclude_defaults=True), **mapping}, indent=2)
            except OSError as exc:
                log.warning("保存 %s 的资产映射失败：%s", token, type(exc).__name__)
        return asset, mapping

    def assess(self, symbol: str, as_of: date, quote: str = "USDT", *, price_setup: bool | None = None) -> dict:
        if not self.cfg.enabled:
            return {}
        base, _, counter = symbol.upper().partition("/")
        if not counter and quote and len(base) > len(quote) and base.endswith(quote.upper()):
            base = base[:-len(quote)]
        token = self.cfg.aliases.get(base, base)
        now = datetime.now(timezone.utc)
        cutoff = now if self.live else decision_cutoff(as_of, self.cfg)
        asset, mapping = self._asset_mapping(token, cutoff)
        context = {"asset": token, "asset_mapping": mapping}
        if asset:
            address = [asset.chain, asset.address]
            context.update(chain=asset.chain, token_address=asset.address)
            rows, metadata = self._series("exchange_flow", address, cutoff, self.nansen_key,
                lambda: sources.exchange_flows(self.client, self.nansen_key, asset,
                                                as_of - timedelta(days=self.cfg.flow_baseline_days + 7), as_of),
                refresh_day=as_of)
            context["exchange_flow"] = metadata | (_flow_metrics(rows, as_of, self.cfg) if rows else {})
            rows, metadata = self._series("holder_concentration", address + [sorted(asset.excluded_holders)], cutoff,
                self.nansen_key, lambda: self._holder_rows(asset, now.date()), history=True)
            context["holder_concentration"] = metadata | (_holder_metrics(rows, as_of, self.min_holder_rise) if rows else {})
        else:
            for kind in ("exchange_flow", "holder_concentration"):
                context[kind] = {"source": "Nansen", "status": mapping["status"]}
        if token and token.isascii() and token.isalnum():
            vip = self.cfg.margin_vip_level
            rows, metadata = self._series("margin_borrow", [token, vip], cutoff, self.margin_key and self.margin_secret,
                lambda: sources.margin_rates(self.client, self.margin_key, self.margin_secret, token, vip, as_of))
            context["margin_borrow"] = metadata | (_borrow_metrics(rows, as_of, self.cfg) if rows else {})
            context["margin_borrow"]["rate_unit"] = "APR %"
        flow = context.get("exchange_flow", {}).get("unusual")
        context["pre_breakout_watch"] = price_setup and flow if price_setup is not None and flow is not None else None
        return context

    def _holder_rows(self, asset, day):
        share = sources.top_holders(self.client, self.nansen_key, asset)
        return [{"date": day.isoformat(), "top10_fraction": share}] if share is not None else []


def price_setup(detection: dict) -> bool:
    structure = detection.get("signals", {}).get("structure", {})
    return bool(detection.get("level") in ("strong", "candidate", "watch") and structure.get("passed")
                and not structure["value"].get("breakout"))


def enrich_detection(result: dict, cfg: AppConfig, as_of: date, *, live: bool) -> dict:
    if not cfg.market_context.enabled or result["verdict"] != Verdict.ACCUMULATING.value:
        return result
    with MarketContext(cfg, live=live) as markets:
        context = markets.assess(result["symbol"], as_of, cfg.universe.quote, price_setup=price_setup(result))
    return {**result, "market_context": context} if context else result
