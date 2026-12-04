"""批量扫描：并发、断点续跑（已有 JSON 结果的币种跳过）。"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .charts import render_chart
from .config import AppConfig
from .market_context import MarketContext, price_setup
from .models import MODEL_VERSION, STAGE_CN, VERDICT_CN, Stage, Verdict
from .pipeline import default_as_of, detect
from .report import safe_name, summary_row, write_json, write_markdown, write_summary

log = logging.getLogger(__name__)
_CHART_LOCK = threading.Lock()  # pyplot 使用全局状态，并发渲染会串图
_PROGRESS_INTERVAL_S = 15


def scan_fingerprint(cfg: AppConfig) -> str:
    payload = {"model": MODEL_VERSION, "config": cfg.model_dump(mode="json", exclude={"market_context"})}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def build_universe(provider, cfg: AppConfig) -> list[str]:
    syms = provider.list_symbols()
    max_cap = cfg.universe.max_market_cap
    log.info("现货初筛通过 %d 个交易对，%s", len(syms), "按市值过滤" if max_cap else "按成交额选取")
    out = []
    for s in syms:
        if max_cap:
            mc = provider.get_market_cap(s["symbol"])
            if mc is not None and mc > max_cap:
                continue
        out.append(s["symbol"])
    if cfg.universe.max_symbols:
        out = out[:cfg.universe.max_symbols]
    log.info("现货币池准备完成，共 %d 个交易对", len(out))
    return out


def scan(symbols: list[str], provider, cfg: AppConfig, out_dir: Path, as_of: date,
         workers: int | None = None, resume: bool = True, chart_watchlist: bool = False) -> tuple[list[dict], dict[str, Path], list[str]]:
    total = len(symbols)
    worker_count = workers or cfg.data.workers
    log.info("准备扫描 %d 个交易对，输出目录 %s", total, out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    charts: dict[str, Path] = {}
    errors: list[str] = []
    todo = []
    fingerprint = scan_fingerprint(cfg)
    # 同一天的资产池可能变化；只清理本扫描器生成、且不再属于本次币池的产物。
    active = set(symbols)
    for jp in (out_dir / "symbols").glob("*.json"):
        try:
            previous = json.loads(jp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (previous.get("scan_fingerprint") and previous.get("as_of") == as_of.isoformat()
                and previous.get("symbol") not in active):
            jp.unlink()
            (out_dir / "charts" / f"{jp.stem}.png").unlink(missing_ok=True)
    for s in symbols:
        jp = out_dir / "symbols" / f"{safe_name(s)}.json"
        if resume and jp.exists():
            try:
                d = json.loads(jp.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                d = {}
            if (d.get("as_of") == as_of.isoformat() and d.get("model_version") == MODEL_VERSION
                    and d.get("scan_fingerprint") == fingerprint):
                results.append(d)
                cp = out_dir / "charts" / f"{safe_name(s)}.png"
                if cp.exists() and (d["verdict"] == Verdict.ACCUMULATING.value or (
                        chart_watchlist and d["verdict"] == Verdict.WATCHING.value)):
                    charts[s] = cp
                continue
        todo.append(s)
    processed = len(results)
    log.info("准备完成，复用 %d 个已有结果，待检测 %d 个，并发 %d", processed, len(todo), worker_count)

    def work(sym: str):
        log.debug("开始检测 %s", sym)
        r = detect(sym, provider, cfg, as_of=as_of)
        chart = None
        want = r.verdict == Verdict.ACCUMULATING or (
            chart_watchlist and r.verdict == Verdict.WATCHING and r.score >= cfg.email.watchlist_min_score)
        if want:
            with _CHART_LOCK:
                log.debug("生成 %s 的证据图", sym)
                chart = render_chart(r, out_dir / "charts" / f"{safe_name(sym)}.png")
        else:
            (out_dir / "charts" / f"{safe_name(sym)}.png").unlink(missing_ok=True)
        d = r.to_dict()
        d["scan_fingerprint"] = fingerprint
        # 完成图表后再提交结果，异常重跑不会跳过未完成图表。
        write_json(d, out_dir)
        return d, chart

    with ThreadPoolExecutor(max_workers=worker_count) as ex:
        futs = {ex.submit(work, s): s for s in todo}
        pending = set(futs)
        while pending:
            done, pending = wait(pending, timeout=_PROGRESS_INTERVAL_S, return_when=FIRST_COMPLETED)
            if not done:
                log.info("现货进度 %d/%d，仍在等待 %d 个检测任务完成", processed, total, len(pending))
            for f in done:
                sym = futs[f]
                processed += 1
                progress = f"现货进度 {processed}/{total}（{processed / total:.1%}）"
                try:
                    d, chart = f.result()
                except Exception as e:  # noqa: BLE001 单币失败不影响整体
                    errors.append(f"{sym}: {e}")
                    log.warning("%s %s 检测失败：%s", progress, sym, e)
                    continue
                results.append(d)
                if chart:
                    charts[sym] = chart
                verdict = Verdict(d["verdict"])
                label = VERDICT_CN[verdict]
                if verdict == Verdict.ACCUMULATING:
                    label = f"{label}（{STAGE_CN[Stage(d['stage'])]}）"
                log.info("%s %s｜%s %.1f 分", progress, sym, label, d["score"])
    hits = sum(d["verdict"] == Verdict.ACCUMULATING.value for d in results)
    log.info("现货检测完成，成功 %d 个，吸筹 %d 个，失败 %d 个", len(results), hits, len(errors))
    return results, charts, errors


def summary_rows(results: list[dict]) -> list[dict]:
    return [summary_row(d) for d in results]


@dataclass
class SpotReport:
    as_of: date
    results: list[dict]
    charts: dict[str, Path]
    errors: list[str]
    notes: list[str]
    summary: Path
    markdown: Path


def scan_spot(provider, cfg: AppConfig, out: Path, as_of: date, symbols: list[str] | None = None,
              workers: int | None = None, resume: bool = True) -> SpotReport:
    log.info("评估日 %s，%s", as_of, "使用指定交易对" if symbols else "构建 Binance 现货币池")
    selected = symbols if symbols else build_universe(provider, cfg)
    out_dir = out / as_of.isoformat()
    results, charts, errors = scan(selected, provider, cfg, out_dir, as_of, workers=workers, resume=resume)
    candidates = [d for d in results if d["verdict"] == Verdict.ACCUMULATING.value] if cfg.market_context.enabled else []
    contexts = {}
    if cfg.market_context.enabled:
        log.info("现货交叉验证：%d 个建仓候选 / %d 个已扫描交易对", len(candidates), len(results))
    if candidates:
        with MarketContext(cfg, live=as_of == default_as_of()) as markets:
            for candidate in sorted(candidates, key=lambda d: (-d["score"], d["symbol"])):
                symbol = candidate["symbol"]
                contexts[symbol] = markets.assess(symbol, as_of, cfg.universe.quote, price_setup=price_setup(candidate))
    for result in results:
        previous = result.pop("market_context", {})
        context = contexts.get(result["symbol"], {})
        if context:
            result["market_context"] = context
        if context != previous:
            write_json(result, out_dir)
    log.info("生成报告和 CSV 汇总，输出目录 %s", out_dir)
    rows = summary_rows(results)
    notes = sorted(set(provider.notes))
    if errors:
        notes.append(f"{len(errors)} 个币种检测失败：" + "; ".join(errors[:10]))
    summary = write_summary(rows, out_dir)
    markdown = write_markdown(results, out_dir, f"庄家吸筹扫描 {as_of}", notes)
    log.info("报告生成完成，写入 %d 条汇总记录", len(rows))
    return SpotReport(as_of, results, charts, errors, notes, summary, markdown)
