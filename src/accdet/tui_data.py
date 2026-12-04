"""终端界面使用的任务参数和扫描结果。"""
from __future__ import annotations

import csv
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from .config import AppConfig
from .market_context import context_columns
from .report import safe_name, summary_row

JobKind = Literal["spot", "futures", "check"]
JOB_LABELS = {"spot": "现货扫描", "futures": "永续扫描", "check": "单币检测"}
FLOW_AMOUNT_FIELDS = tuple(
    f"exchange_flow_{direction}_{period}_tokens"
    for period in ("24h", "7d") for direction in ("inflow", "outflow", "net_outflow")
)
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Job:
    kind: JobKind
    symbols: list[str]
    as_of: date | None = None
    limit: int | None = None
    data_dir: Path | None = None
    fresh: bool = False
    email: bool = False
    chart: bool = False


@dataclass
class Results:
    kind: JobKind
    rows: list[dict]
    summary: Path | None = None
    markdown: Path | None = None
    detection: dict | None = None
    chart: Path | None = None

    def spot_details(self, symbol: str) -> tuple[dict, Path | None]:
        if self.summary is None:
            return self.detection or {}, self.chart
        directory = self.summary.parent
        name = safe_name(symbol)
        if Path(name).name != name or name in ("", ".", ".."):
            return {}, None
        details = {}
        try:
            raw = json.loads((directory / "symbols" / f"{name}.json").read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict) and raw.get("symbol") == symbol:
                details = raw
        except (OSError, ValueError):
            pass
        chart = directory / "charts" / f"{name}.png"
        return details, chart if chart.is_file() else None

    def evaluation_day(self, row: dict, detection: dict) -> date | None:
        try:
            if self.kind == "futures":
                cutoff = datetime.fromisoformat(row.get("cutoff_utc") or "")
                if cutoff.tzinfo is None:
                    cutoff = cutoff.replace(tzinfo=timezone.utc)
                return cutoff.astimezone(timezone.utc).date() - timedelta(days=1)
            value = detection.get("as_of") or (self.summary.parent.name if self.summary else "")
            return date.fromisoformat(value)
        except (TypeError, ValueError, OverflowError):
            return None


def read_summary(path: Path) -> Results:
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        fields = set(reader.fieldnames or [])
        if {"symbol", "status"} <= fields:
            return Results("futures", list(reader), summary=path)
        if {"symbol", "score"} <= fields:
            report = path.with_name("report.md")
            results = Results("spot", list(reader), summary=path, markdown=report if report.is_file() else None)
            if not set(FLOW_AMOUNT_FIELDS) <= fields:
                for row in results.rows:
                    if not row.get("symbol"):
                        continue
                    detection, _ = results.spot_details(row["symbol"])
                    try:
                        columns = context_columns(detection.get("market_context", {}))
                    except AttributeError:
                        continue  # 旧版或不完整的 JSON 仍可显示 CSV 汇总。
                    for key, value in columns.items():
                        if value is not None and row.get(key) in (None, ""):
                            row[key] = value
            return results
    raise ValueError(f"无法识别汇总文件 {path}")


def query_context(symbol: str, as_of: date, cfg: AppConfig) -> dict:
    from .market_context import MarketContext
    from .pipeline import default_as_of

    with MarketContext(cfg, live=as_of == default_as_of()) as markets:
        return context_columns(markets.assess(symbol, as_of, cfg.universe.quote))


def run_job(job: Job, cfg: AppConfig, out: Path) -> tuple[Results, str]:
    from .market_context import enrich_detection
    from .pipeline import default_as_of, detect
    from .providers.binance_provider import BinanceProvider
    from .providers.csv_provider import CsvProvider

    log.info("启动%s", JOB_LABELS[job.kind])
    if job.kind == "check":
        symbol = job.symbols[0]
        log.info("检测 %s，日线来源 %s", symbol, job.data_dir or "Binance")
        if job.data_dir:
            result = detect(symbol, CsvProvider(job.data_dir), cfg, as_of=job.as_of)
        else:
            provider = BinanceProvider(cfg)
            with provider.client:
                result = detect(symbol, provider, cfg, as_of=job.as_of)
        chart = None
        if job.chart:
            from .charts import render_chart

            log.info("生成 %s 的证据图", symbol)
            chart = render_chart(result, out / "check" / f"{safe_name(symbol)}_{result.as_of}.png")
        detection = enrich_detection(result.to_dict(), cfg, result.as_of,
                                      live=job.data_dir is None and result.as_of == default_as_of())
        return Results("check", [summary_row(detection)], detection=detection, chart=chart), f"完成 · {symbol}"

    if job.kind == "futures":
        from .perpetuals import scan_perpetuals

        holders = CsvProvider(job.data_dir) if job.data_dir else None
        provider = BinanceProvider(cfg)
        with provider.client:
            rows, path = scan_perpetuals(provider, out / "futures", job.symbols or None, job.limit, holders)
        unavailable = sum(row["status"] in ("读取失败", "数据不足") for row in rows)
        return Results("futures", rows, summary=path), f"完成 · {len(rows)} 个合约 · {unavailable} 个无法评估"

    from .models import Verdict
    from .notify import send_scan_email
    from .scanner import scan_spot, summary_rows

    scan_cfg = cfg.model_copy(deep=True)
    if job.limit is not None:
        scan_cfg.universe.max_symbols = job.limit
    provider = BinanceProvider(scan_cfg)
    with provider.client:
        report = scan_spot(provider, scan_cfg, out, job.as_of or default_as_of(), job.symbols, resume=not job.fresh)
    hits = sum(row["verdict"] == Verdict.ACCUMULATING.value for row in report.results)
    status = f"完成 · {len(report.results)} 个现货交易对 · 吸筹 {hits} · 失败 {len(report.errors)}"
    try:
        send_scan_email(report, scan_cfg.email, job.email)
    except Exception as exc:
        log.error("邮件发送失败：%s", exc)
        status += " · 邮件发送失败"
    return Results("spot", summary_rows(report.results), report.summary, report.markdown), status
